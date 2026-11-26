// Proposal statuses and how they are shown, shared by the desktop and phone layouts.
export const PROPOSAL_STATUSES = ["draft", "sent", "pending", "accepted", "declined"];

export function titleize(value: string) {
  return value.replace(/_/g, " ").replace(/\b\w/g, (letter) => letter.toUpperCase());
}

export function proposalStatusColor(status?: string) {
  switch (status) {
    case "accepted":
      return "green";
    case "declined":
      return "red";
    case "sent":
      return "blue";
    case "pending":
      return "orange";
    default:
      return "gray";
  }
}
