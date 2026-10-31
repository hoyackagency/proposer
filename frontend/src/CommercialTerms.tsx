import { useEffect, useState } from "react";
import { Button, FormControl, FormLabel, HStack, Input, Stack, useToast } from "@chakra-ui/react";
import { useMutation } from "@tanstack/react-query";
import { api, PaymentTerms, Proposal } from "./api/client";

export function CommercialTerms({ proposal, onSaved }: { proposal: Proposal; onSaved: () => void }) {
  const proposalId = proposal.id;
  const toast = useToast();
  const [supportPercent, setSupportPercent] = useState("");
  const [paymentType, setPaymentType] = useState("");
  const [advancePercent, setAdvancePercent] = useState("20");
  const [reviewDays, setReviewDays] = useState("");
  const [netDays, setNetDays] = useState("");
  const [weeklyLimit, setWeeklyLimit] = useState("");
  const [pinnedExperience, setPinnedExperience] = useState("");
  const [excludedExperience, setExcludedExperience] = useState("");
  useEffect(() => {
    setSupportPercent(proposal.support_annual_percent == null ? "" : String(proposal.support_annual_percent));
    setPaymentType(proposal.payment_terms?.type ?? "");
    setAdvancePercent(String(proposal.payment_terms?.advance_percent ?? 20));
    setReviewDays(proposal.payment_terms?.review_days ? String(proposal.payment_terms.review_days) : "");
    setNetDays(proposal.payment_terms?.net_days ? String(proposal.payment_terms.net_days) : "");
    setWeeklyLimit(proposal.payment_terms?.weekly_hours_limit ? String(proposal.payment_terms.weekly_hours_limit) : "");
    setPinnedExperience((proposal.experience?.pinned ?? []).join(", "));
    setExcludedExperience((proposal.experience?.excluded ?? []).join(", "));
  }, [proposal]);
  // Commercial terms save on their own, so other panels' saves never overwrite terms set through MCP.
  const commercialTermsMutation = useMutation({
    mutationFn: () =>
      api.updateProposal(proposalId, {
        support_annual_percent: supportPercent === "" ? null : Number(supportPercent),
        payment_terms: paymentType
          ? {
              // Untouched additive fields survive unrelated saves. A deliberate type change clears fee-only facts.
              ...proposal.payment_terms,
              ...(paymentType !== proposal.payment_terms?.type ? { monthly_amount: null, term_months: null, monthly_ceiling: null, weekly_hours_limit: null } : {}),
              type: paymentType as PaymentTerms["type"],
              advance_percent: Number(advancePercent) || 0,
              review_days: reviewDays ? Number(reviewDays) : null,
              net_days: netDays ? Number(netDays) : null,
              // Hourly only; blank lets the writer use the pricing model's weekly pace.
              ...(paymentType === "upwork_hourly" ? { weekly_hours_limit: weeklyLimit ? Number(weeklyLimit) : null } : {}),
            }
          : null,
        experience: { pinned: splitIds(pinnedExperience), excluded: splitIds(excludedExperience) },
      }),
    onSuccess: () => {
      onSaved();
      toast({ status: "success", title: "Commercial terms saved" });
    },
    onError: (error) => {
      toast({ status: "error", title: "Save failed", description: error instanceof Error ? error.message : "Unknown error" });
    },
  });
  return (
    <Stack spacing={3}>
      <FormControl>
        <FormLabel>Ongoing support (% of total project price per year; blank or 0 = not offered)</FormLabel>
        <Input type="number" min={0} max={100} value={supportPercent} onChange={(event) => setSupportPercent(event.target.value)} />
      </FormControl>
      <FormControl>
        <FormLabel htmlFor="commercial-payment-type">Payment terms</FormLabel>
        <select id="commercial-payment-type" className="select" value={paymentType} onChange={(event) => setPaymentType(event.target.value)}>
          <option value="">Read from constraints (legacy)</option>
          <option value="upwork_escrow">Upwork escrow per milestone</option>
          <option value="upwork_hourly">Upwork hourly, billed weekly (no advance, no escrow)</option>
          <option value="deposit_monthly">Deposit then monthly</option>
          <option value="substantial_completion">On substantial completion</option>
          <option value="net">On milestone acceptance, net days</option>
          {proposal.payment_terms?.type === "monthly_fee" && <option value="monthly_fee">Monthly fee (${proposal.payment_terms.monthly_amount?.toLocaleString()}/month for {proposal.payment_terms.term_months} months)</option>}
        </select>
      </FormControl>
      <HStack>
        <Input type="number" min={0} max={100} placeholder="Advance %" value={advancePercent} onChange={(event) => setAdvancePercent(event.target.value)} isDisabled={!paymentType || paymentType === "upwork_hourly"} />
        <Input type="number" min={1} placeholder="Review days" value={reviewDays} onChange={(event) => setReviewDays(event.target.value)} isDisabled={!paymentType} />
        <Input type="number" min={1} placeholder="Net days" value={netDays} onChange={(event) => setNetDays(event.target.value)} isDisabled={!paymentType || paymentType === "upwork_hourly"} />
        {paymentType === "upwork_hourly" && <Input type="number" min={1} max={80} placeholder="Weekly hour limit" aria-label="Weekly hour limit" value={weeklyLimit} onChange={(event) => setWeeklyLimit(event.target.value)} />}
      </HStack>
      <FormControl>
        <FormLabel>Relevant experience: pinned ids (comma separated)</FormLabel>
        <Input value={pinnedExperience} onChange={(event) => setPinnedExperience(event.target.value)} placeholder="e.g. sage-expertise" />
      </FormControl>
      <FormControl>
        <FormLabel>Relevant experience: excluded ids</FormLabel>
        <Input value={excludedExperience} onChange={(event) => setExcludedExperience(event.target.value)} />
      </FormControl>
      <Button colorScheme="blue" variant="outline" onClick={() => commercialTermsMutation.mutate()} isLoading={commercialTermsMutation.isPending}>
        Save Commercial Terms
      </Button>
    </Stack>
  );
}

function splitIds(value: string): string[] { return value.split(",").map(id => id.trim()).filter(Boolean); }
