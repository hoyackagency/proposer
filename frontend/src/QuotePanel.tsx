import { useEffect, useId, useState } from "react";
import {
  Badge, Box, Button, FormControl, FormLabel, Heading, HStack, IconButton, Input, SimpleGrid, Stack, Switch, Table,
  Tbody, Td, Text, Th, Thead, Tr, useToast,
} from "@chakra-ui/react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { ArrowDown, ArrowUp, Pencil, Trash2 } from "lucide-react";
import { api, Proposal, Quote, QuoteLine, QuoteTerms, QuoteTotals } from "./api/client";
import { billingLabel, formatMoney, plainError } from "./quoteFormat";
import { LineFormMode, QuoteLineForm } from "./QuoteLineForm";

export const GOV_QUOTE_NOTE = "Quote lines are available on standard proposals.";

// The quote is independent of the draft: these edits only refetch the quote, never save, write or review the draft.
// Editing quote lines never starts another review; while the automatic review is running the API refuses line and
// terms changes (409) and the panel shows that detail through its existing error display.
export function QuotePanel({ proposal }: { proposal: Proposal }) {
  if (proposal.proposal_template !== "default") {
    return (
      <Box aria-disabled="true" opacity={0.6} borderWidth="1px" borderColor="gray.200" borderRadius="6px" p={3}>
        <Text color="gray.600">{GOV_QUOTE_NOTE}</Text>
      </Box>
    );
  }
  return <StandardQuotePanel proposal={proposal} />;
}

function StandardQuotePanel({ proposal }: { proposal: Proposal }) {
  const proposalId = proposal.id;
  const queryClient = useQueryClient();
  const toast = useToast();
  const quoteKey = ["quote", proposalId];
  const quote = useQuery({ queryKey: quoteKey, queryFn: () => api.quote(proposalId) });
  const [formMode, setFormMode] = useState<LineFormMode | null>(null);
  const refetch = () => queryClient.invalidateQueries({ queryKey: quoteKey });
  const setQuote = (data: Quote) => queryClient.setQueryData(quoteKey, data);
  const onError = (title: string) => (error: unknown) => toast({ status: "error", title, description: plainError(error) });

  const toggleOptional = useMutation({
    mutationFn: (line: QuoteLine) => api.updateQuoteLine(proposalId, line.id as string, { optional: !line.optional }),
    onSuccess: refetch,
    onError: onError("Could not change the line"),
  });
  const removeLine = useMutation({
    mutationFn: (line: QuoteLine) => api.deleteQuoteLine(proposalId, line.id as string),
    onSuccess: refetch,
    onError: onError("Could not delete the line"),
  });
  const reorder = useMutation({
    mutationFn: (lineIds: string[]) => api.reorderQuoteLines(proposalId, lineIds),
    onSuccess: setQuote,
    onError: onError("Could not reorder the lines"),
  });
  const applyOffering = useMutation({
    mutationFn: () => api.applyOfferingItems(proposalId),
    onSuccess: (data) => {
      setQuote(data);
      toast({ status: "success", title: "Offering items added" });
    },
    onError: onError("Could not add the offering items"),
  });

  if (quote.isLoading) return <Text color="gray.500">Loading the quote...</Text>;
  if (quote.isError || !quote.data) return <Text color="red.600">Could not load the quote: {plainError(quote.error)}</Text>;

  const { lines, terms, totals, presets } = quote.data;
  const storedIds = lines.filter((line) => line.id !== null).map((line) => line.id as string);
  const move = (lineId: string, step: -1 | 1) => {
    const order = [...storedIds];
    const at = order.indexOf(lineId);
    const to = at + step;
    if (at < 0 || to < 0 || to >= order.length) return;
    [order[at], order[to]] = [order[to], order[at]];
    reorder.mutate(order);
  };

  return (
    <Stack spacing={5}>
      <TotalsStrip totals={totals} />
      <Box overflowX="auto">
        <Table size="sm">
          <Thead>
            <Tr>
              <Th>Item</Th>
              <Th>Billing</Th>
              <Th isNumeric>Qty</Th>
              <Th isNumeric>Unit price</Th>
              <Th isNumeric>Amount</Th>
              <Th>Covers (scope)</Th>
              <Th>Optional</Th>
              <Th color="gray.400">Internal (cost, margin)</Th>
              <Th />
            </Tr>
          </Thead>
          <Tbody>
            {lines.map((line, index) => (
              <Tr key={line.id ?? `labor-${index}`}>
                <Td>
                  <Text fontWeight="600">{line.name}</Text>
                  {line.id === null && <Badge colorScheme="gray">from pricing</Badge>}
                </Td>
                <Td>{billingLabel(line.billing)}</Td>
                <Td isNumeric>{line.quantity} {line.unit}</Td>
                <Td isNumeric>{formatMoney(line.unit_price)}</Td>
                <Td isNumeric>
                  {formatMoney(line.amount)}
                  {line.periods != null && <Text fontSize="xs" color="gray.500">× {line.periods} = {formatMoney(line.contract_value)}</Text>}
                </Td>
                <Td maxW="260px" whiteSpace="normal">{line.scope_ref}</Td>
                <Td>
                  {line.id !== null && (
                    <Switch
                      aria-label={`Optional: ${line.name}`}
                      isChecked={line.optional}
                      onChange={() => toggleOptional.mutate(line)}
                      isDisabled={toggleOptional.isPending}
                    />
                  )}
                </Td>
                <Td>
                  <InternalCost line={line} />
                </Td>
                <Td>
                  {line.id !== null && (
                    <HStack spacing={1}>
                      <IconButton aria-label={`Move ${line.name} up`} icon={<ArrowUp size={14} />} size="xs" variant="ghost"
                        isDisabled={storedIds.indexOf(line.id) === 0 || reorder.isPending} onClick={() => move(line.id as string, -1)} />
                      <IconButton aria-label={`Move ${line.name} down`} icon={<ArrowDown size={14} />} size="xs" variant="ghost"
                        isDisabled={storedIds.indexOf(line.id) === storedIds.length - 1 || reorder.isPending} onClick={() => move(line.id as string, 1)} />
                      <IconButton aria-label={`Edit ${line.name}`} icon={<Pencil size={14} />} size="xs" variant="ghost"
                        onClick={() => setFormMode({ kind: "edit", line })} />
                      <IconButton aria-label={`Delete ${line.name}`} icon={<Trash2 size={14} />} size="xs" variant="ghost" colorScheme="red"
                        isDisabled={removeLine.isPending}
                        onClick={() => { if (window.confirm(`Delete the line "${line.name}"?`)) removeLine.mutate(line); }} />
                    </HStack>
                  )}
                </Td>
              </Tr>
            ))}
            {!lines.length && (
              <Tr><Td colSpan={9}><Text color="gray.500">No lines yet. Pricing rows appear here once the proposal is priced.</Text></Td></Tr>
            )}
          </Tbody>
        </Table>
      </Box>
      {formMode ? (
        <QuoteLineForm
          key={formMode.kind === "edit" ? formMode.line.id : formMode.kind}
          proposalId={proposalId}
          mode={formMode}
          quoteTermMonths={terms.term_months}
          onDone={() => { setFormMode(null); refetch(); }}
          onCancel={() => setFormMode(null)}
        />
      ) : (
        <HStack flexWrap="wrap">
          <Button size="sm" colorScheme="blue" variant="outline" onClick={() => setFormMode({ kind: "catalog" })}>Add from catalog</Button>
          <Button size="sm" variant="outline" onClick={() => setFormMode({ kind: "adhoc" })}>Add a line</Button>
          {proposal.offering_id && (
            <Button size="sm" variant="ghost" onClick={() => applyOffering.mutate()} isLoading={applyOffering.isPending}>
              Add the offering's items
            </Button>
          )}
        </HStack>
      )}
      <TermsForm proposalId={proposalId} terms={terms} presets={presets} onSaved={setQuote} />
      <QuoteVersions proposalId={proposalId} />
    </Stack>
  );
}

function InternalCost({ line }: { line: QuoteLine }) {
  if (line.unit_cost == null) return null;
  // A percentage of the API's price and cost, shown to the owner only; no money is computed here.
  const margin = line.unit_price > 0 ? Math.round((1 - line.unit_cost / line.unit_price) * 100) : null;
  return (
    <Text fontSize="xs" color="gray.500">
      {formatMoney(line.unit_cost)}{margin !== null ? ` · ${margin}%` : ""}
    </Text>
  );
}

function TotalsStrip({ totals }: { totals: QuoteTotals }) {
  const cells: [string, number][] = [
    ["One-time", totals.one_time_total],
    ["Monthly", totals.monthly_recurring],
    ["Annual", totals.annual_recurring],
    ["First year", totals.first_year_total],
    ["Contract value", totals.contract_value],
    ["Due at signing", totals.due_at_signing],
  ];
  return (
    <SimpleGrid columns={{ base: 2, md: 3, xl: 6 }} spacing={2}>
      {cells.map(([label, value]) => (
        <Box key={label} borderWidth="1px" borderColor="gray.200" borderRadius="6px" px={3} py={2}>
          <Text fontSize="xs" color="gray.500" textTransform="uppercase">{label}</Text>
          <Text fontWeight="700">{formatMoney(value)}</Text>
        </Box>
      ))}
    </SimpleGrid>
  );
}

const RENEWALS: [QuoteTerms["renewal"], string][] = [
  ["renew", "Renews for the same term"],
  ["month_to_month", "Then month to month"],
  ["end", "Ends at the end of the term"],
];
const DEPOSIT_BASES: [QuoteTerms["deposit_basis"], string][] = [
  ["labor_only", "Project deposit only"],
  ["one_time_percent", "Also a percentage of one-time items"],
  ["contract_value_percent", "Percentage of the full contract value"],
  ["recurring_periods", "Recurring fees up front"],
];
const DEPOSIT_PERIODS: [NonNullable<QuoteTerms["deposit_period"]>, string][] = [
  ["month", "First month"],
  ["quarter", "First quarter"],
  ["half", "First 6 months"],
  ["year", "First year"],
];

function TermsForm({ proposalId, terms, presets, onSaved }: {
  proposalId: string;
  terms: QuoteTerms;
  presets: Quote["presets"];
  onSaved: (data: Quote) => void;
}) {
  const id = useId();
  const toast = useToast();
  const [form, setForm] = useState<QuoteTerms>(terms);
  const [months, setMonths] = useState(String(terms.term_months));
  const [preset, setPreset] = useState("");
  // Reset only when the stored terms change, so a line edit's refetch keeps unsaved term edits.
  const storedTerms = JSON.stringify(terms);
  useEffect(() => {
    setForm(terms);
    setMonths(String(terms.term_months));
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [storedTerms]);
  const choosePreset = (label: string) => {
    setPreset(label);
    const chosen = presets.find((entry) => entry.label === label);
    if (chosen) {
      setForm(chosen.terms);
      setMonths(String(chosen.terms.term_months));
    }
  };
  const save = useMutation({
    mutationFn: () => api.setQuoteTerms(proposalId, {
      ...form,
      term_months: Number(months),
      deposit_period: form.deposit_basis === "recurring_periods" ? form.deposit_period ?? "month" : null,
    }),
    onSuccess: (data) => {
      onSaved(data);
      setPreset("");
      toast({ status: "success", title: "Quote terms saved" });
    },
  });
  return (
    <Stack spacing={3}>
      <Heading size="xs" color="gray.500" textTransform="uppercase">Terms</Heading>
      <FormControl maxW="420px">
        <FormLabel htmlFor={`${id}-preset`}>Preset</FormLabel>
        <select id={`${id}-preset`} className="select" value={preset} onChange={(event) => choosePreset(event.target.value)}>
          <option value="">Choose a preset...</option>
          {presets.map((entry) => <option key={entry.label} value={entry.label}>{entry.label}</option>)}
        </select>
      </FormControl>
      <HStack align="start" flexWrap="wrap">
        <FormControl maxW="150px">
          <FormLabel>Term (months)</FormLabel>
          <Input type="number" min={1} max={120} value={months} onChange={(event) => setMonths(event.target.value)} />
        </FormControl>
        <FormControl maxW="260px">
          <FormLabel htmlFor={`${id}-renewal`}>Renewal</FormLabel>
          <select id={`${id}-renewal`} className="select" value={form.renewal}
            onChange={(event) => setForm({ ...form, renewal: event.target.value as QuoteTerms["renewal"] })}>
            {RENEWALS.map(([value, label]) => <option key={value} value={value}>{label}</option>)}
          </select>
        </FormControl>
        <FormControl maxW="320px">
          <FormLabel htmlFor={`${id}-deposit`}>Deposit basis</FormLabel>
          <select id={`${id}-deposit`} className="select" value={form.deposit_basis}
            onChange={(event) => setForm({ ...form, deposit_basis: event.target.value as QuoteTerms["deposit_basis"] })}>
            {DEPOSIT_BASES.map(([value, label]) => <option key={value} value={value}>{label}</option>)}
          </select>
        </FormControl>
        {form.deposit_basis === "recurring_periods" && (
          <FormControl maxW="200px">
            <FormLabel htmlFor={`${id}-period`}>Paid up front</FormLabel>
            <select id={`${id}-period`} className="select" value={form.deposit_period ?? "month"}
              onChange={(event) => setForm({ ...form, deposit_period: event.target.value as QuoteTerms["deposit_period"] })}>
              {DEPOSIT_PERIODS.map(([value, label]) => <option key={value} value={value}>{label}</option>)}
            </select>
          </FormControl>
        )}
      </HStack>
      {save.isError && <Text color="red.600" fontSize="sm" role="alert">{plainError(save.error)}</Text>}
      <Button size="sm" colorScheme="blue" variant="outline" alignSelf="start" onClick={() => save.mutate()} isLoading={save.isPending}>
        Save terms
      </Button>
    </Stack>
  );
}

function QuoteVersions({ proposalId }: { proposalId: string }) {
  const queryClient = useQueryClient();
  const toast = useToast();
  const versions = useQuery({ queryKey: ["quote-versions", proposalId], queryFn: () => api.quoteVersions(proposalId) });
  const freeze = useMutation({
    mutationFn: () => api.freezeQuote(proposalId),
    onSuccess: (version) => {
      queryClient.invalidateQueries({ queryKey: ["quote-versions", proposalId] });
      toast({ status: "success", title: `Quote version ${version.number} is the current one` });
    },
    onError: (error) => toast({ status: "error", title: "Could not freeze the quote", description: plainError(error) }),
  });
  return (
    <Stack spacing={2}>
      <HStack justify="space-between">
        <Heading size="xs" color="gray.500" textTransform="uppercase">Versions</Heading>
        <Button size="sm" variant="outline" onClick={() => freeze.mutate()} isLoading={freeze.isPending}>Freeze version</Button>
      </HStack>
      {(versions.data ?? []).map((version) => (
        <Text key={version.id} fontSize="sm">
          v{version.number} · {new Date(version.created_at).toLocaleString()} · {version.reason}
        </Text>
      ))}
      {versions.isSuccess && !versions.data.length && <Text color="gray.500" fontSize="sm">No frozen versions yet.</Text>}
    </Stack>
  );
}
