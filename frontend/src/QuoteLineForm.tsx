import { useId, useState } from "react";
import { Box, Button, Checkbox, FormControl, FormHelperText, FormLabel, HStack, Input, Stack, Text, Textarea } from "@chakra-ui/react";
import { useMutation, useQuery } from "@tanstack/react-query";
import { api, CatalogItem, QuoteLine, QuoteLineFields } from "./api/client";
import { allowedBillings, Billing, billingLabel, changedFields, formatMoney, ITEM_KINDS, ItemKind, numberOrNull, plainError } from "./quoteFormat";

export type LineFormMode = { kind: "catalog" } | { kind: "adhoc" } | { kind: "edit"; line: QuoteLine };

type FormState = {
  name: string;
  description: string;
  kind: ItemKind;
  unit: string;
  billing: Billing;
  quantity: string;
  unit_price: string;
  unit_cost: string;
  term_months: string;
  taxable: boolean;
  deposit_included: boolean;
  optional: boolean;
  scope_ref: string;
  clin: string;
};

const BLANK: FormState = {
  name: "", description: "", kind: "one_time_fee", unit: "each", billing: "one_time", quantity: "1", unit_price: "",
  unit_cost: "", term_months: "", taxable: false, deposit_included: true, optional: false, scope_ref: "", clin: "",
};

function fromLine(line: QuoteLine, quoteTermMonths: number): FormState {
  return {
    name: line.name,
    description: line.description,
    kind: line.kind as ItemKind,
    unit: line.unit,
    billing: line.billing as Billing,
    quantity: String(line.quantity),
    unit_price: String(line.unit_price),
    unit_cost: line.unit_cost == null ? "" : String(line.unit_cost),
    // GET /quote reports the effective term; blank means the line follows the quote's term.
    term_months: line.term_months == null || line.term_months === quoteTermMonths ? "" : String(line.term_months),
    taxable: line.taxable,
    deposit_included: line.deposit_included,
    optional: line.optional,
    scope_ref: line.scope_ref,
    clin: line.clin ?? "",
  };
}

function toFields(form: FormState): Omit<QuoteLineFields, "quantity_basis" | "position"> {
  return {
    name: form.name.trim(),
    description: form.description,
    kind: form.kind,
    unit: form.unit.trim() || "each",
    billing: form.billing,
    quantity: Number(form.quantity),
    unit_price: Number(form.unit_price),
    unit_cost: numberOrNull(form.unit_cost),
    taxable: form.taxable,
    term_months: numberOrNull(form.term_months),
    deposit_included: form.deposit_included,
    optional: form.optional,
    scope_ref: form.scope_ref.trim(),
    clin: form.clin.trim() || null,
  };
}

export function QuoteLineForm({ proposalId, mode, quoteTermMonths, onDone, onCancel }: {
  proposalId: string;
  mode: LineFormMode;
  quoteTermMonths: number;
  onDone: () => void;
  onCancel: () => void;
}) {
  const id = useId();
  const [initial] = useState<FormState>(() => (mode.kind === "edit" ? fromLine(mode.line, quoteTermMonths) : BLANK));
  const [form, setForm] = useState<FormState>(initial);
  const [item, setItem] = useState<CatalogItem | null>(null);
  const [search, setSearch] = useState("");
  const [showMore, setShowMore] = useState(false);
  const patch = (changes: Partial<FormState>) => setForm((current) => ({ ...current, ...changes }));
  const setKind = (kind: ItemKind) => {
    const billings = allowedBillings(kind);
    patch({ kind, billing: billings.includes(form.billing) ? form.billing : billings[0] });
  };

  const catalog = useQuery({
    queryKey: ["catalog-items", "picker", search.trim()],
    queryFn: () => api.catalogItems({ active: true, q: search }),
    enabled: mode.kind === "catalog",
  });

  const save = useMutation({
    mutationFn: async () => {
      if (mode.kind === "edit") {
        const changes = changedFields(toFields(initial), toFields(form));
        if (Object.keys(changes).length) await api.updateQuoteLine(proposalId, mode.line.id as string, changes);
        return;
      }
      if (mode.kind === "catalog") {
        await api.addQuoteLine(proposalId, {
          item_id: item?.id,
          quantity: Number(form.quantity),
          scope_ref: form.scope_ref.trim(),
          optional: form.optional,
          ...(form.unit_price.trim() ? { unit_price: Number(form.unit_price) } : {}),
          ...(form.term_months.trim() ? { term_months: Number(form.term_months) } : {}),
        });
        return;
      }
      await api.addQuoteLine(proposalId, toFields(form));
    },
    onSuccess: onDone,
  });

  const scopeMissing = !form.scope_ref.trim();
  const canSave = !scopeMissing && (mode.kind !== "catalog" || item !== null) && (mode.kind === "catalog" || (form.name.trim() !== "" && form.unit_price.trim() !== ""));
  const title = mode.kind === "edit" ? `Edit ${mode.line.name}` : mode.kind === "catalog" ? "Add from catalog" : "Add a line";

  return (
    <Box borderWidth="1px" borderColor="gray.200" borderRadius="6px" p={3}>
      <Stack spacing={3}>
        <Text fontWeight="700">{title}</Text>
        {mode.kind === "catalog" && (
          <FormControl>
            <FormLabel>Search the catalog</FormLabel>
            <Input value={search} onChange={(event) => setSearch(event.target.value)} placeholder="Name, SKU or description" />
            <Stack spacing={1} mt={2} maxH="220px" overflowY="auto">
              {(catalog.data ?? []).slice(0, 20).map((entry) => (
                <Box
                  key={entry.id}
                  as="button"
                  type="button"
                  textAlign="left"
                  borderWidth="1px"
                  borderColor={entry.id === item?.id ? "blue.400" : "gray.200"}
                  bg={entry.id === item?.id ? "blue.50" : "white"}
                  borderRadius="6px"
                  px={3}
                  py={2}
                  onClick={() => setItem(entry)}
                >
                  <Text fontWeight="600">{entry.name}{entry.sku ? ` (${entry.sku})` : ""}</Text>
                  <Text color="gray.600" fontSize="sm">{billingLabel(entry.billing)} · {formatMoney(entry.unit_price)} per {entry.unit}</Text>
                </Box>
              ))}
              {catalog.isSuccess && !catalog.data.length && <Text color="gray.500" fontSize="sm">No active catalog items match.</Text>}
            </Stack>
          </FormControl>
        )}
        {mode.kind !== "catalog" && (
          <>
            <FormControl isRequired>
              <FormLabel>Name</FormLabel>
              <Input value={form.name} onChange={(event) => patch({ name: event.target.value })} />
            </FormControl>
            <HStack align="start" flexWrap="wrap">
              <FormControl maxW="240px">
                <FormLabel htmlFor={`${id}-kind`}>Kind</FormLabel>
                <select id={`${id}-kind`} className="select" value={form.kind} onChange={(event) => setKind(event.target.value as ItemKind)}>
                  {ITEM_KINDS.map((entry) => <option key={entry.value} value={entry.value}>{entry.label}</option>)}
                </select>
              </FormControl>
              <FormControl maxW="200px">
                <FormLabel htmlFor={`${id}-billing`}>Billing</FormLabel>
                <select id={`${id}-billing`} className="select" value={form.billing} onChange={(event) => patch({ billing: event.target.value as Billing })}>
                  {allowedBillings(form.kind).map((billing) => <option key={billing} value={billing}>{billingLabel(billing)}</option>)}
                </select>
              </FormControl>
            </HStack>
          </>
        )}
        <HStack align="start" flexWrap="wrap">
          <FormControl maxW="140px">
            <FormLabel>Quantity</FormLabel>
            <Input type="number" min={0} step="any" value={form.quantity} onChange={(event) => patch({ quantity: event.target.value })} />
          </FormControl>
          {mode.kind !== "catalog" && (
            <>
              <FormControl maxW="140px">
                <FormLabel>Unit</FormLabel>
                <Input value={form.unit} onChange={(event) => patch({ unit: event.target.value })} />
              </FormControl>
              <FormControl maxW="180px" isRequired>
                <FormLabel>Unit price ($)</FormLabel>
                <Input type="number" min={0} step="0.01" value={form.unit_price} onChange={(event) => patch({ unit_price: event.target.value })} />
              </FormControl>
            </>
          )}
        </HStack>
        <FormControl isRequired isInvalid={scopeMissing && form !== initial}>
          <FormLabel>Covers (scope)</FormLabel>
          <Input value={form.scope_ref} onChange={(event) => patch({ scope_ref: event.target.value })} placeholder="The deliverable or scope this line pays for" />
          <FormHelperText>Required: what in the scope this line covers.</FormHelperText>
        </FormControl>
        <Checkbox isChecked={form.optional} onChange={(event) => patch({ optional: event.target.checked })}>
          Optional (offered, not in the totals)
        </Checkbox>
        <Button variant="link" size="sm" alignSelf="start" onClick={() => setShowMore((open) => !open)}>
          {showMore ? "Fewer options" : "More options"}
        </Button>
        {showMore && (
          <Stack spacing={3} pl={3} borderLeftWidth="2px" borderColor="gray.100">
            {mode.kind === "catalog" ? (
              <HStack align="start" flexWrap="wrap">
                <FormControl maxW="200px">
                  <FormLabel>Price override ($)</FormLabel>
                  <Input type="number" min={0} step="0.01" value={form.unit_price} placeholder={item ? String(item.unit_price) : "Catalog price"} onChange={(event) => patch({ unit_price: event.target.value })} />
                </FormControl>
                <FormControl maxW="200px">
                  <FormLabel>Term (months)</FormLabel>
                  <Input type="number" min={1} max={120} value={form.term_months} placeholder="Quote term" onChange={(event) => patch({ term_months: event.target.value })} />
                </FormControl>
              </HStack>
            ) : (
              <>
                <FormControl>
                  <FormLabel>Description</FormLabel>
                  <Textarea rows={2} value={form.description} onChange={(event) => patch({ description: event.target.value })} />
                </FormControl>
                <HStack align="start" flexWrap="wrap">
                  <FormControl maxW="200px">
                    <FormLabel>Term (months)</FormLabel>
                    <Input type="number" min={1} max={120} value={form.term_months} placeholder="Quote term" onChange={(event) => patch({ term_months: event.target.value })} />
                  </FormControl>
                  <FormControl maxW="200px">
                    <FormLabel>CLIN</FormLabel>
                    <Input value={form.clin} onChange={(event) => patch({ clin: event.target.value })} />
                  </FormControl>
                  <FormControl maxW="220px">
                    <FormLabel color="gray.500">Internal cost per unit ($)</FormLabel>
                    <Input type="number" min={0} step="0.01" value={form.unit_cost} onChange={(event) => patch({ unit_cost: event.target.value })} />
                    <FormHelperText>Internal only; never printed.</FormHelperText>
                  </FormControl>
                </HStack>
                <HStack spacing={6} flexWrap="wrap">
                  <Checkbox isChecked={form.taxable} onChange={(event) => patch({ taxable: event.target.checked })}>Taxable</Checkbox>
                  <Checkbox isChecked={form.deposit_included} onChange={(event) => patch({ deposit_included: event.target.checked })}>Counts toward the deposit</Checkbox>
                </HStack>
              </>
            )}
          </Stack>
        )}
        {save.isError && <Text color="red.600" fontSize="sm" role="alert">{plainError(save.error)}</Text>}
        <HStack>
          <Button colorScheme="blue" size="sm" onClick={() => save.mutate()} isDisabled={!canSave} isLoading={save.isPending}>
            {mode.kind === "edit" ? "Save line" : "Add line"}
          </Button>
          <Button variant="ghost" size="sm" onClick={onCancel}>Cancel</Button>
        </HStack>
      </Stack>
    </Box>
  );
}
