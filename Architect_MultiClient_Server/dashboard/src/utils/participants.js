/** Unique participants of a room, excluding egress bots (EG_...), same rule as the room summary. */
export const countParticipants = (participants) => {
  if (!Array.isArray(participants)) return 0;

  const identities = participants
    .map((p) => p?.participant_identity)
    .filter((identity) => identity && !String(identity).startsWith('EG_'));

  return new Set(identities).size;
};
