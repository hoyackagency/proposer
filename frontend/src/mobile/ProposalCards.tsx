import { Box, HStack, Stack, Text } from "@chakra-ui/react";
import { ChevronRight } from "lucide-react";
import type { Proposal } from "../api/client";
import { PROPOSAL_STATUSES, titleize } from "../proposalStatus";

/** The status picker, sized for a thumb. */
export function StatusSelect({ value, disabled, label, onChange }: { value: string; disabled?: boolean; label: string; onChange: (status: string) => void }) {
  return (
    <select className="select phone-status-select" aria-label={label} value={value} disabled={disabled} onChange={(event) => onChange(event.target.value)}>
      {PROPOSAL_STATUSES.map((status) => (
        <option key={status} value={status}>{titleize(status)}</option>
      ))}
    </select>
  );
}

/** The proposal list on a phone: one card per proposal, the whole card opens it, the status changes in place.
 *  Deleting is left to the desktop table. */
export function ProposalCards({ proposals, clientName, campaignNames, pendingId, onOpen, onStatusChange }: {
  proposals: Proposal[];
  clientName: (proposal: Proposal) => string;
  campaignNames: (proposal: Proposal) => string;
  pendingId?: string;
  onOpen: (id: string) => void;
  onStatusChange: (id: string, status: string) => void;
}) {
  return (
    <Stack spacing={2} as="ul" listStyleType="none">
      {proposals.map((proposal) => {
        const campaigns = campaignNames(proposal);
        return (
          <Box as="li" key={proposal.id} className="phone-card">
            <button type="button" className="phone-card-open" onClick={() => onOpen(proposal.id)}>
              <Box minW={0}>
                <Text fontWeight="700" noOfLines={2}>{proposal.title}</Text>
                <Text color="gray.600" fontSize="sm" noOfLines={1}>
                  {clientName(proposal)}{campaigns && campaigns !== "None" ? ` · ${campaigns}` : ""}
                </Text>
              </Box>
              <ChevronRight size={18} aria-hidden style={{ flexShrink: 0 }} />
            </button>
            <HStack justify="space-between" mt={2}>
              <Text color="gray.600" fontSize="sm">Status</Text>
              <StatusSelect
                value={proposal.status}
                label={`Status of ${proposal.title}`}
                disabled={pendingId === proposal.id}
                onChange={(status) => onStatusChange(proposal.id, status)}
              />
            </HStack>
          </Box>
        );
      })}
    </Stack>
  );
}
