// Client-side search for the Proposals list: the list endpoint already returns every proposal,
// so filtering happens in the browser.
export type ProposalFilterRow = {
  title: string;
  project_name?: string;
  status: string;
  clientName: string;
  campaignNames: string;
};

export type ProposalFilter = {
  query: string;
  status: string; // "" means every status
};

export function matchesProposalFilter(row: ProposalFilterRow, filter: ProposalFilter): boolean {
  if (filter.status && row.status !== filter.status) return false;
  const terms = filter.query.toLowerCase().split(/\s+/).filter(Boolean);
  if (!terms.length) return true;
  const haystack = [row.title, row.project_name ?? "", row.clientName, row.campaignNames, row.status]
    .join(" ")
    .toLowerCase();
  // Every word must appear somewhere, so "acme portal" finds Acme's portal proposal.
  return terms.every((term) => haystack.includes(term));
}
