import { useId, useState } from "react";
import { Badge, Box, Button, FormControl, FormLabel, Heading, HStack, Input, Stack, Text, useToast } from "@chakra-ui/react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api, OfferingItemDetail } from "./api/client";
import { billingLabel, formatMoney, numberOrNull, plainError } from "./quoteFormat";
import { valueLabel } from "./labels";

type MappingForm = { item_id: string; quantity: string; requirement: "required" | "optional"; scope_note: string; unit_price: string; term_months: string };

const BLANK: MappingForm = { item_id: "", quantity: "1", requirement: "required", scope_note: "", unit_price: "", term_months: "" };

function toForm(mapping: OfferingItemDetail): MappingForm {
  return {
    item_id: mapping.item_id,
    quantity: String(mapping.quantity),
    requirement: mapping.requirement,
    scope_note: mapping.scope_note,
    unit_price: mapping.unit_price == null ? "" : String(mapping.unit_price),
    term_months: mapping.term_months == null ? "" : String(mapping.term_months),
  };
}

/** The catalog items an offering maps; required ones become quote lines on new proposals of that offering. */
export function OfferingItems({ offeringKey }: { offeringKey: string }) {
  const id = useId();
  const queryClient = useQueryClient();
  const toast = useToast();
  const mappings = useQuery({ queryKey: ["offering-items", offeringKey], queryFn: () => api.offeringItems(offeringKey) });
  const catalog = useQuery({ queryKey: ["catalog-items", "picker", ""], queryFn: () => api.catalogItems({ active: true }) });
  const [form, setForm] = useState<MappingForm>(BLANK);
  const [editing, setEditing] = useState(false); // editing an existing mapping: its item cannot change
  const [showMore, setShowMore] = useState(false);
  const patch = (changes: Partial<MappingForm>) => setForm((current) => ({ ...current, ...changes }));
  const refresh = () => queryClient.invalidateQueries({ queryKey: ["offering-items", offeringKey] });
  const rows = mappings.data ?? [];

  const save = useMutation({
    mutationFn: () => {
      const existing = rows.find((row) => row.item_id === form.item_id);
      return api.putOfferingItem(offeringKey, form.item_id, {
        item_id: form.item_id,
        quantity: Number(form.quantity),
        requirement: form.requirement,
        position: existing ? existing.position : rows.length,
        scope_note: form.scope_note,
        unit_price: numberOrNull(form.unit_price),
        term_months: numberOrNull(form.term_months),
      });
    },
    onSuccess: () => {
      setForm(BLANK);
      setEditing(false);
      refresh();
    },
  });
  const remove = useMutation({
    mutationFn: (itemId: string) => api.deleteOfferingItem(offeringKey, itemId),
    onSuccess: refresh,
    onError: (error) => toast({ status: "error", title: "Could not remove the item", description: plainError(error) }),
  });

  return (
    <Stack spacing={3}>
      <Heading size="xs" color="gray.500" textTransform="uppercase">Items</Heading>
      <Text color="gray.600" fontSize="sm">Required items are added as quote lines to new proposals of this offering.</Text>
      {rows.map((row) => (
        <HStack key={row.id} justify="space-between" borderWidth="1px" borderColor="gray.200" borderRadius="6px" px={3} py={2}>
          <Box>
            <HStack>
              <Text fontWeight="600">{row.item.name}</Text>
              <Badge colorScheme={row.requirement === "required" ? "blue" : "gray"}>{valueLabel(row.requirement)}</Badge>
            </HStack>
            <Text color="gray.600" fontSize="sm">
              {row.quantity} × {formatMoney(row.unit_price ?? row.item.unit_price)} · {billingLabel(row.item.billing)}
              {row.scope_note ? ` · ${row.scope_note}` : ""}
            </Text>
          </Box>
          <HStack>
            <Button size="xs" variant="ghost" onClick={() => { setForm(toForm(row)); setEditing(true); setShowMore(row.unit_price != null || row.term_months != null); }}>Edit</Button>
            <Button size="xs" variant="ghost" colorScheme="red" isDisabled={remove.isPending} onClick={() => remove.mutate(row.item_id)}>Remove</Button>
          </HStack>
        </HStack>
      ))}
      {mappings.isSuccess && !rows.length && <Text color="gray.500" fontSize="sm">No items mapped yet.</Text>}
      <HStack align="end" flexWrap="wrap">
        <FormControl maxW="280px">
          <FormLabel htmlFor={`${id}-item`}>Catalog item</FormLabel>
          <select id={`${id}-item`} className="select" value={form.item_id} disabled={editing} onChange={(event) => patch({ item_id: event.target.value })}>
            <option value="">Choose an item...</option>
            {(catalog.data ?? []).map((item) => <option key={item.id} value={item.id}>{item.name}</option>)}
          </select>
        </FormControl>
        <FormControl maxW="110px">
          <FormLabel>Quantity</FormLabel>
          <Input type="number" min={0} step="any" value={form.quantity} onChange={(event) => patch({ quantity: event.target.value })} />
        </FormControl>
        <FormControl maxW="160px">
          <FormLabel htmlFor={`${id}-requirement`}>Requirement</FormLabel>
          <select id={`${id}-requirement`} className="select" value={form.requirement} onChange={(event) => patch({ requirement: event.target.value as MappingForm["requirement"] })}>
            <option value="required">Required</option>
            <option value="optional">Optional</option>
          </select>
        </FormControl>
        <FormControl maxW="280px">
          <FormLabel>Covers (scope note)</FormLabel>
          <Input value={form.scope_note} onChange={(event) => patch({ scope_note: event.target.value })} />
        </FormControl>
      </HStack>
      <Button variant="link" size="sm" alignSelf="start" onClick={() => setShowMore((open) => !open)}>
        {showMore ? "Fewer options" : "More options"}
      </Button>
      {showMore && (
        <HStack align="start" pl={3} borderLeftWidth="2px" borderColor="gray.100">
          <FormControl maxW="200px">
            <FormLabel>Price override ($)</FormLabel>
            <Input type="number" min={0} step="0.01" value={form.unit_price} placeholder="Catalog price" onChange={(event) => patch({ unit_price: event.target.value })} />
          </FormControl>
          <FormControl maxW="200px">
            <FormLabel>Term (months)</FormLabel>
            <Input type="number" min={1} max={120} value={form.term_months} placeholder="Quote term" onChange={(event) => patch({ term_months: event.target.value })} />
          </FormControl>
        </HStack>
      )}
      {save.isError && <Text color="red.600" fontSize="sm" role="alert">{plainError(save.error)}</Text>}
      <HStack>
        <Button size="sm" colorScheme="blue" variant="outline" onClick={() => save.mutate()} isDisabled={!form.item_id} isLoading={save.isPending}>
          Save item
        </Button>
        {form !== BLANK && <Button size="sm" variant="ghost" onClick={() => { setForm(BLANK); setEditing(false); }}>Clear</Button>}
      </HStack>
    </Stack>
  );
}
