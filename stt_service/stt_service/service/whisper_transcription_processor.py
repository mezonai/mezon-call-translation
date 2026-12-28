"""
Whisper Transcription Processor - BATCHED REDIS MODE

Transcription flow with Redis-based batched sending:
1. Download audio from MinIO
2. Transcribe and collect segments in memory
3. Send batches of segments as Redis tasks (normally 50 segments per task)
4. Orchestrator will consume tasks and save to MongoDB progressively
"""

import asyncio
import logging
import tempfile
import shutil
import threading
from concurrent.futures import Future, wait
from typing import Optional, Dict, List, Any
from pathlib import Path
from dataclasses import dataclass

import numpy as np
from minio import Minio
from stt_service.service.redis.redis_producer_service import RedisProducerService
from stt_service.service.whisper_vad_transcriber import (
    VadWhisperTranscriber,
)
from stt_service.utils.decorator import singleton

from stt_service.config import get_config
from stt_service.constants.constants import WHISPER_SAMPLE_RATE
from stt_service.models import TranscriptionStreamTask, SaveTranscriptionTask

logger = logging.getLogger(__name__)


def _pcm16_bytes_to_float32(raw_bytes: bytes) -> np.ndarray:
    """
    Converts a raw, headerless PCM16 mono buffer (audio-ingestion PLAN.md D6
    -- record-service's capture format) directly into the normalized float32
    array faster_whisper's WhisperModel.transcribe() accepts as `audio`.

    Bypasses transcribe()'s default path entirely: when `audio` is anything
    other than a np.ndarray, it calls decode_audio() (faster_whisper/audio.py),
    which shells out to PyAV to auto-detect the input's container/format --
    that fails hard on headerless raw PCM (av.error.InvalidDataError:
    "Invalid data found when processing input"), since there's no header for
    it to sniff. Passing a np.ndarray skips that branch
    (`if not isinstance(audio, np.ndarray): audio = decode_audio(...)`).

    Does the exact same int16 -> float32 conversion decode_audio() itself
    does internally (`astype(np.float32) / 32768.0`) so the numeric range
    Whisper's feature extractor sees is identical either way.
    """
    # Defensive: drop a stray trailing byte rather than let np.frombuffer
    # raise on a non-multiple-of-2 buffer (shouldn't happen in practice).
    if len(raw_bytes) % 2:
        raw_bytes = raw_bytes[:-1]
    samples = np.frombuffer(raw_bytes, dtype=np.int16)
    return samples.astype(np.float32) / 32768.0


@dataclass
class TranscriptionSegment:
    """A segment of transcribed text with timestamps."""
    start: float
    end: float
    text: str
    confidence: Optional[float]
    metadata: Dict[str, Any] = None

    def to_dict(self) -> dict:
        return {
            "start": self.start,
            "end": self.end,
            "text": self.text,
            "confidence": self.confidence,
            "metadata": self.metadata,
        }


@singleton
class WhisperTranscriptionProcessor:
    """
    Processor that transcribes audio files using Whisper and streams batches to Redis.
    
    Flow:
    1. Download audio from MinIO
    2. Transcribe audio and stream batches to Redis as segments are collected
    3. Send batch immediately when CHUNK_BATCH_SIZE segments are ready
    4. On success: send final "completed" marker task
    5. On error: send "failed" marker task to notify consumer
    6. Orchestrator consumer saves batches to MongoDB and updates track status
    7. Cleanup temp files
    """
    
    # Configuration
    CHUNK_BATCH_SIZE = 50  # Send to Redis every configured number of segments
    SAVE_STREAM_KEY = "save_transcription:stream"  # Redis stream for save tasks
    
    def __init__(self):
        self._config = get_config()
        self._minio_client: Optional[Minio] = None
        self._transcriber: Optional[VadWhisperTranscriber] = None
        self._initialized = False
        self._temp_dir: Optional[Path] = None
        self._redis_producer: Optional[RedisProducerService] = None
        self.CHUNK_BATCH_SIZE = getattr(self._config, "transcript", getattr(self._config, "Transcirpt", None)).chunk_size
        if self.CHUNK_BATCH_SIZE < 1:
            raise ValueError("TRANSCRIPT_CHUNK_SIZE must be at least 1")
        logger.info("WhisperTranscriptionProcessor created (batched Redis mode)")
    
    async def initialize(self):
        """Initialize MinIO client, Whisper model, Redis producer, and temp directory."""
        if self._initialized:
            return
        
        logger.info("Initializing WhisperTranscriptionProcessor...")
        
        # Initialize Redis producer for save tasks
        self._redis_producer = RedisProducerService.get_instance(
            task_class=SaveTranscriptionTask,
            stream_key=self.SAVE_STREAM_KEY
        )
        await self._redis_producer.connect()
        logger.info("✅ Redis producer connected")
        
        # Create temp directory for audio files
        self._temp_dir = Path(tempfile.gettempdir()) / "whisper_transcriptions"
        self._temp_dir.mkdir(parents=True, exist_ok=True)
        logger.info(f"📁 Temp directory: {self._temp_dir}")
        
        # Initialize MinIO client
        minio_config = self._config.minio
        self._minio_client = Minio(
            minio_config.endpoint,
            access_key=minio_config.access_key,
            secret_key=minio_config.secret_key,
            secure=minio_config.secure,
        )
        logger.info(f"✅ MinIO client connected to {minio_config.endpoint}")
        
        # Verify bucket exists
        try:
            if not self._minio_client.bucket_exists(minio_config.bucket):
                raise RuntimeError(f"Bucket '{minio_config.bucket}' does not exist")
        except Exception as e:
            logger.error(f"Failed to verify MinIO bucket: {e}")
            raise
        
        # Initialize the tested VAD Whisper engine.  Keep the legacy
        # faster-whisper behavior: model_size is a model name and faster-
        # whisper resolves/downloads its own Hugging Face cache.
        whisper_config = self._config.whisper
        configured_language = whisper_config.language.strip()
        logger.info(
            "Loading Whisper model '%s' via faster-whisper (CPU, compute_type=%s)...",
            whisper_config.model_size,
            whisper_config.compute_type,
        )
        self._transcriber = VadWhisperTranscriber(
            model_size=whisper_config.model_size,
            compute_type=whisper_config.compute_type,
            cpu_threads=whisper_config.cpu_threads,
            temperature=whisper_config.temperature,
            # An empty legacy WHISPER_LANGUAGE meant auto-detect; preserve
            # that behaviour while supporting the clearer value "auto".
            language=None if not configured_language or configured_language.lower() == "auto" else configured_language,
            vad_model_path=self._config.vad.model_path,
        )
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(None, self._transcriber.initialize)
        logger.info("Whisper model loaded: %s", whisper_config.model_size)

        # We now feed raw PCM16 straight in as a pre-decoded np.ndarray
        # (see _pcm16_bytes_to_float32), skipping decode_audio()'s own
        # resampling step entirely -- so the capture format MUST already
        # match what the model's feature extractor expects, or every
        # transcription would silently run on mis-rated audio (sped
        # up/slowed down) instead of loudly failing like before. Raw
        # capture is always mono (audio-ingestion PLAN.md D6); fail fast at
        # startup rather than per-task if that ever stops being true.
        audio_config = self._config.audio
        if audio_config.sample_rate != WHISPER_SAMPLE_RATE:
            raise RuntimeError(
                f"Capture sample_rate ({audio_config.sample_rate}) does not match "
                f"Whisper's required sampling_rate ({WHISPER_SAMPLE_RATE}) -- raw PCM is fed "
                f"in directly without resampling, see _pcm16_bytes_to_float32."
            )
        if audio_config.channels != 1:
            raise RuntimeError(
                f"Capture channels ({audio_config.channels}) != 1 -- raw PCM is assumed "
                f"mono and fed in directly without deinterleaving, see _pcm16_bytes_to_float32."
            )

        self._initialized = True
    
    async def _download_from_minio(self, filename: str) -> tuple[Path, float]:
        """
        Download audio file from MinIO to temp directory.
        
        Args:
            filename: Path to file in MinIO bucket
            
        Returns:
            Tuple of (local_path, file_size_mb)
            
        Raises:
            RuntimeError: If download fails
        """
        if not self._minio_client:
            raise RuntimeError("MinIO client not initialized")
        
        if not self._temp_dir:
            raise RuntimeError("Temp directory not initialized")
        
        if not filename or filename.strip() == "":
            raise ValueError("Filename cannot be empty")
        
        # Create safe local filename
        safe_filename = Path(filename).name
        local_path = self._temp_dir / safe_filename
        
        # Check if file exists in MinIO and get size
        try:
            stat = self._minio_client.stat_object(
                self._config.minio.bucket,
                filename
            )
            file_size_mb = stat.size / (1024 * 1024)
            logger.info(f"📦 File size: {file_size_mb:.2f} MB")
        except Exception as e:
            logger.error(f"File not found in MinIO: {filename}")
            raise RuntimeError(f"File not found in MinIO: {filename}") from e
        
        # Download file
        logger.info(f"⬇️  Downloading {filename} to {local_path}...")
        
        try:
            loop = asyncio.get_event_loop()
            
            def do_download():
                self._minio_client.fget_object(
                    self._config.minio.bucket,
                    filename,
                    str(local_path)
                )
            
            await loop.run_in_executor(None, do_download)
            
            if not local_path.exists():
                raise RuntimeError(f"Download failed: {local_path} does not exist")
            
            downloaded_size_mb = local_path.stat().st_size / (1024 * 1024)
            logger.info(f"✅ Downloaded {downloaded_size_mb:.2f} MB to {local_path}")
            
            return local_path, file_size_mb
            
        except Exception as e:
            logger.error(f"Failed to download {filename}: {e}")
            if local_path.exists():
                local_path.unlink()
            raise RuntimeError(f"Failed to download {filename}") from e

    async def _transcribe_and_stream_batches(
        self,
        audio_path: Path,
        track_ref_id: str,
    ) -> tuple[int, str]:
        """
        Transcribe audio and stream batches to Redis as they're collected.
        Sends batch immediately when CHUNK_BATCH_SIZE is reached.
        
        Args:
            audio_path: Path to audio file
            track_ref_id: Egress ID / Track reference
            
        Returns:
            Tuple of (number of batches sent, full transcript text)
        """
        if not self._transcriber:
            raise RuntimeError("Whisper model not initialized")
        transcriber = self._transcriber
        
        if not audio_path.exists():
            raise FileNotFoundError(f"Audio file not found: {audio_path}")
        
        if not self._redis_producer:
            raise RuntimeError("Redis producer not initialized")
        
        logger.info(f"🎤 Starting transcription for {audio_path.name}...")
        
        # A single-slot queue plus producer acknowledgements preserves the
        # production contract: complete and enqueue one 50-segment batch
        # before decoding the next batch.  It also bounds memory for a long
        # recording when Redis is temporarily slower than ASR.
        batch_queue: asyncio.Queue[tuple[str, Any, Future[None] | None]] = asyncio.Queue(maxsize=1)

        # Run transcription in thread pool
        loop = asyncio.get_running_loop()
        # Set when the consumer below stops reading the queue (error or
        # cancellation), so the thread never blocks forever on put()/ack.
        consumer_stopped = threading.Event()

        def transcribe_in_thread():
            """Transcribe audio and send batches via queue"""
            class DeliveryFailed(Exception):
                """Redis-side failure; the outer task retry owns recovery."""

            class ConsumerStopped(Exception):
                """The consumer coroutine exited; nobody will read or ack."""

            def wait_unless_stopped(future: Future) -> Any:
                # Poll completion with wait() rather than result(timeout=...):
                # since Python 3.11 the latter's timeout is the builtin
                # TimeoutError, indistinguishable from a Redis timeout.
                while True:
                    done, _ = wait([future], timeout=0.5)
                    if done:
                        return future.result()
                    if consumer_stopped.is_set():
                        future.cancel()
                        raise ConsumerStopped()

            def publish(message_type: str, data: Any, wait_for_enqueue: bool) -> None:
                acknowledgement: Future[None] | None = Future() if wait_for_enqueue else None
                put_future = asyncio.run_coroutine_threadsafe(
                    batch_queue.put((message_type, data, acknowledgement)), loop
                )
                wait_unless_stopped(put_future)
                if acknowledgement is not None:
                    try:
                        wait_unless_stopped(acknowledgement)
                    except ConsumerStopped:
                        raise
                    except Exception as error:
                        raise DeliveryFailed() from error

            try:
                # If the file is a standard container format (e.g. .ogg, .wav, .mp3),
                # we must decode it using PyAV (via faster_whisper's decode_audio)
                # rather than blindly reading raw bytes as PCM16, which creates static noise.
                from faster_whisper.audio import decode_audio

                if audio_path.suffix.lower() in ('.ogg', '.wav', '.mp3', '.m4a', '.webm'):
                    logger.info(f"Decoding container format {audio_path.suffix} using PyAV")
                    audio_array = decode_audio(str(audio_path), sampling_rate=WHISPER_SAMPLE_RATE)
                else:
                    logger.info("Assuming raw headerless PCM16 format")
                    audio_array = _pcm16_bytes_to_float32(audio_path.read_bytes())

                prepared_audio = transcriber.prepare_audio(audio_array)
                
                # Collect segments into batches
                current_batch = []
                base_meta = {
                    "engine": "whisper_word_pack_v1",
                    "timestamp_source": "vad_span",
                }

                def take_dropped() -> List[Dict[str, Any]]:
                    """Segments dropped since the last batch, ready to send."""
                    dropped = [
                        {
                            "start": segment.start,
                            "end": segment.end,
                            "text": segment.text,
                            "filter_reason": segment.filter_reason,
                            "metadata": {**base_meta, **segment.metadata},
                        }
                        for segment in prepared_audio.dropped
                    ]
                    prepared_audio.dropped.clear()
                    return dropped
                
                for vad_segment in transcriber.iter_segments(prepared_audio):
                    if consumer_stopped.is_set():
                        return
                        
                    segment = TranscriptionSegment(
                        start=vad_segment.start,
                        end=vad_segment.end,
                        text=vad_segment.text,
                        confidence=None,
                        metadata={**base_meta, **(vad_segment.metadata or {})}
                    )
                    
                    segment_dict = segment.to_dict()
                    current_batch.append(segment_dict)
                    
                    # When batch is full, send it immediately
                    if len(current_batch) >= self.CHUNK_BATCH_SIZE:
                        publish('batch', (current_batch.copy(), take_dropped()), wait_for_enqueue=True)
                        current_batch.clear()
                
                stats = prepared_audio.stats
                logger.info(
                    "Transcription stats for %s: audio=%.1fs speech=%.1fs spans=%d chunks=%d "
                    "whisper_calls=%d rerun_empty=%d rerun_repetition=%d dropped_repetition=%d decode=%.1fs",
                    audio_path.name,
                    len(prepared_audio.audio) / WHISPER_SAMPLE_RATE,
                    prepared_audio.duration_after_vad_sec,
                    len(prepared_audio.spans),
                    len(prepared_audio.packed_chunks),
                    stats.whisper_calls,
                    stats.rerun_empty,
                    stats.rerun_repetition,
                    stats.dropped_repetition,
                    stats.elapsed_sec,
                )

                # Send remaining segments as final batch; it may hold only dropped ones
                dropped = take_dropped()
                if current_batch or dropped:
                    publish('batch', (current_batch, dropped), wait_for_enqueue=True)
                
                # Signal completion
                publish(
                    'done',
                    {"duration_after_vad_sec": prepared_audio.duration_after_vad_sec},
                    wait_for_enqueue=True,
                )
            except (DeliveryFailed, ConsumerStopped):
                # The coroutine that writes Redis already has the original
                # error. Do not enqueue a failed marker after a partially
                # delivered batch; retry of the source task handles it.
                return
            except Exception as e:
                logger.error(f"❌ Transcription failed in thread: {e}", exc_info=True)
                # Signal error
                try:
                    wait_unless_stopped(
                        asyncio.run_coroutine_threadsafe(batch_queue.put(('error', str(e), None)), loop)
                    )
                except ConsumerStopped:
                    return
        
        # Start transcription in thread
        transcription_task = loop.run_in_executor(None, transcribe_in_thread)
        
        # Process batches as they arrive
        chunk_index = 0
        total_segments = 0
        full_text_parts: list[str] = []
        
        try:
            while True:
                msg_type, data, acknowledgement = await batch_queue.get()
                
                if msg_type == 'batch':
                    batch_segments, dropped_segments = data
                    total_segments += len(batch_segments)
                    full_text_parts.extend(
                        segment["text"] for segment in batch_segments if segment["text"]
                    )
                    
                    timed_segments = batch_segments or dropped_segments
                    start_time = timed_segments[0]['start']
                    end_time = timed_segments[-1]['end']
                    
                    task = SaveTranscriptionTask(
                        track_ref_id=track_ref_id,
                        segments=batch_segments,
                        chunk_index=chunk_index,
                        start_time=start_time,
                        end_time=end_time,
                        item_count=len(batch_segments),
                        is_final=False,
                        status="pending",
                        dropped_segments=dropped_segments,
                    )
                    
                    try:
                        await self._redis_producer.enqueue(task)
                    except Exception as error:
                        if acknowledgement is not None and not acknowledgement.done():
                            acknowledgement.set_exception(error)
                        raise
                    if acknowledgement is not None:
                        acknowledgement.set_result(None)
                    
                    logger.info(
                        f"📥 Sent batch {chunk_index + 1}: "
                        f"{len(batch_segments)} segments, {len(dropped_segments)} dropped, "
                        f"time={start_time:.1f}-{end_time:.1f}s"
                    )
                    
                    chunk_index += 1
                    
                elif msg_type == 'done':
                    # Send final marker task
                    final_task = SaveTranscriptionTask(
                        track_ref_id=track_ref_id,
                        segments=[],
                        chunk_index=chunk_index,
                        start_time=0.0,
                        end_time=0.0,
                        item_count=0,
                        is_final=True,
                        status="completed",
                        duration_after_vad_sec=data["duration_after_vad_sec"],
                    )
                    try:
                        await self._redis_producer.enqueue(final_task)
                    except Exception as error:
                        if acknowledgement is not None and not acknowledgement.done():
                            acknowledgement.set_exception(error)
                        raise
                    if acknowledgement is not None:
                        acknowledgement.set_result(None)
                    
                    logger.info(
                        f"✅ Transcription complete: {total_segments} segments, "
                        f"{chunk_index} batches sent"
                    )
                    break
                    
                elif msg_type == 'error':
                    error_msg = data
                    
                    # Send failed task to notify consumer
                    failed_task = SaveTranscriptionTask(
                        track_ref_id=track_ref_id,
                        segments=[],
                        chunk_index=chunk_index,
                        start_time=0.0,
                        end_time=0.0,
                        item_count=0,
                        is_final=True,
                        status="failed",
                    )
                    await self._redis_producer.enqueue(failed_task)
                    logger.info("📤 Sent failed task to Redis for consumer to mark track as failed")
                    
                    # Wait for thread to complete
                    await transcription_task
                    
                    raise RuntimeError(f"Whisper transcription failed: {error_msg}")
            
            # Wait for thread to complete
            await transcription_task
            
            return chunk_index, " ".join(full_text_parts)
            
        except asyncio.CancelledError:
            # Don't block cancellation on the thread; it exits at its next
            # segment or publish once it sees consumer_stopped.
            consumer_stopped.set()
            raise
        except Exception as e:
            # Ensure thread completes even on error
            consumer_stopped.set()
            await transcription_task
            raise e
    
    
    def _cleanup_temp_file(self, file_path: Path):
        """
        Remove temporary audio file.
        
        Args:
            file_path: Path to file to remove
        """
        try:
            if file_path.exists():
                file_path.unlink()
                logger.debug(f"🗑️  Cleaned up temp file: {file_path.name}")
        except Exception as e:
            logger.warning(f"Failed to cleanup temp file {file_path}: {e}")
    
    async def process(self, task: TranscriptionStreamTask) -> str:
        """
        Process a transcription task by streaming batches to Redis.
        
        Main entry point that orchestrates the entire transcription flow:
        1. Initialize resources
        2. Download audio from MinIO
        3. Transcribe and stream batches to Redis as they're collected
        4. On error, send failed task to notify consumer
        5. Cleanup temp files
        
        Args:
            task: TranscriptionStreamTask with file information
            
        Returns:
            Full transcribed text
            
        Raises:
            RuntimeError: If any step fails
        """
        await self.initialize()
        
        logger.info(f"🎯 Processing transcription task: {task.filename}")
        logger.info(f"   Egress: {task.egress_id}\n")
        
        local_file: Optional[Path] = None
        track_ref_id = task.egress_id
        
        try:
            # STEP 1: Download audio from MinIO
            local_file, file_size_mb = await self._download_from_minio(task.filename)
            
            # STEP 2: Transcribe and stream batches to Redis
            # Batches are sent immediately when CHUNK_BATCH_SIZE is reached
            # If transcription fails, a failed task is sent to notify consumer
            num_batches, full_text = await self._transcribe_and_stream_batches(
                audio_path=local_file,
                track_ref_id=track_ref_id,
            )
            
            # STEP 3: Log final results
            logger.info(
                f"\n{'='*60}\n"
                f"✅ TRANSCRIPTION COMPLETE - BATCHES STREAMED TO REDIS\n"
                f"{'='*60}\n"
                f"File: {task.filename}\n"
                f"Size: {file_size_mb:.2f} MB\n"
                f"Batches sent: {num_batches}\n"
                f"Track ID: {track_ref_id}\n"
                f"Status: All batches sent to Redis queue\n"
                f"{'='*60}"
            )
            
            return full_text
            
        except Exception as e:
            logger.error(f"❌ Failed to process transcription: {e}")
            raise
            
        finally:
            # STEP 4: Always cleanup temp file
            if local_file:
                self._cleanup_temp_file(local_file)
    
    async def shutdown(self):
        """
        Cleanup resources and temp directory.
        
        Should be called when shutting down the service.
        """
        logger.info("Shutting down WhisperTranscriptionProcessor...")
        
        # Cleanup temp directory
        if self._temp_dir and self._temp_dir.exists():
            try:
                shutil.rmtree(self._temp_dir)
                logger.info(f"🗑️  Removed temp directory: {self._temp_dir}")
            except Exception as e:
                logger.warning(f"Failed to remove temp directory: {e}")
        
        # Close Redis producer
        if self._redis_producer:
            await self._redis_producer.close()
        
        # Release model/VAD references before the worker is torn down.
        if self._transcriber:
            self._transcriber.shutdown()

        # Reset state
        self._transcriber = None
        self._minio_client = None
        self._redis_producer = None
        self._initialized = False
        
        logger.info("✅ WhisperTranscriptionProcessor shutdown complete")



# ============================================================
# PUBLIC API
# ============================================================



async def transcribe_task(task: TranscriptionStreamTask) -> str:
    """
    Convenience function to transcribe a task.
    
    Can be used directly as the processor for TranscriptionQueueService:
        queue_service.set_processor(transcribe_task)
    
    Args:
        task: TranscriptionStreamTask to process
        
    Returns:
        Full transcribed text
    """
    processor = WhisperTranscriptionProcessor()
    return await processor.process(task)
