import { useId, useState } from "react";
import {
  Box, Button, Checkbox, Divider, Drawer, DrawerBody, DrawerCloseButton, DrawerContent, DrawerFooter, DrawerHeader,
  DrawerOverlay, FormControl, FormHelperText, FormLabel, Heading, HStack, Input, Stack, Switch, Table, Tbody, Td, Text,
  Textarea, Th, Thead, Tr, useToast,
} from "@chakra-ui/react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api, CatalogItem, CatalogItemCreate } from "./api/client";
import { allowedBillings, Billing, billingLabel, changedFields, formatMoney, ITEM_KINDS, ItemKind, kindLabel, numberOrNull, plainError } from "./quoteFormat";

export function CatalogPage() {
  const queryClient = useQueryClient();
  const toast = useToast();
  const [kind, setKind] = useState("");
  const [search, setSearch] = useState("");
  const [showInactive, setShowInactive] = useState(false);
  const [editing, setEditing] = useState<CatalogItem | "new" | null>(null);
  const id = useId();
  const items = useQuery({
    queryKey: ["catalog-items", "page", kind, search.trim(), showInactive],
    queryFn: () => api.catalogItems({ kind: kind || undefined, q: search, active: !showInactive }),
  });
  const refresh = () => queryClient.invalidateQueries({ queryKey: ["catalog-items"] });
  const toggleActive = useMutation({
    mutationFn: (item: CatalogItem) => api.updateCatalogItem(item.id, { active: !item.active }),
    onSuccess: refresh,
    onError: (error) => toast({ status: "error", title: "Could not change the item", description: plainError(error) }),
  });

  return (
    <Box borderWidth="1px" borderColor="gray.200" borderRadius="8px" bg="white" p={4}>
      <HStack justify="space-between" mb={3}>
        <Heading size="sm">Catalog</Heading>
        <Button colorScheme="blue" size="sm" onClick={() => setEditing("new")}>+ New Item</Button>
      </HStack>
      <Divider mb={3} />
      <Stack spacing={4}>
        <HStack align="end" flexWrap="wrap" spacing={4}>
          <FormControl maxW="320px">
            <FormLabel>Search</FormLabel>
            <Input value={search} onChange={(event) => setSearch(event.target.value)} placeholder="Name, SKU or description" />
          </FormControl>
          <FormControl maxW="240px">
            <FormLabel htmlFor={`${id}-kind`}>Kind</FormLabel>
            <select id={`${id}-kind`} className="select" value={kind} onChange={(event) => setKind(event.target.value)}>
              <option value="">All kinds</option>
              {ITEM_KINDS.map((entry) => <option key={entry.value} value={entry.value}>{entry.label}</option>)}
            </select>
          </FormControl>
          <FormControl display="flex" alignItems="center" gap={3} w="auto">
            <FormLabel mb={0} htmlFor={`${id}-inactive`}>Inactive only</FormLabel>
            <Switch id={`${id}-inactive`} isChecked={showInactive} onChange={(event) => setShowInactive(event.target.checked)} />
          </FormControl>
        </HStack>
        <Box overflowX="auto">
          <Table size="sm">
            <Thead>
              <Tr>
                <Th>Name</Th>
                <Th>Kind</Th>
                <Th>Billing</Th>
                <Th isNumeric>Price</Th>
                <Th color="gray.400" isNumeric>Internal cost</Th>
                <Th>Active</Th>
                <Th />
              </Tr>
            </Thead>
            <Tbody>
              {(items.data ?? []).map((item) => (
                <Tr key={item.id}>
                  <Td>
                    <Text fontWeight="600">{item.name}</Text>
                    {item.sku && <Text fontSize="xs" color="gray.500">{item.sku}</Text>}
                  </Td>
                  <Td>{kindLabel(item.kind)}</Td>
                  <Td>{billingLabel(item.billing)}</Td>
                  <Td isNumeric>{formatMoney(item.unit_price)} / {item.unit}</Td>
                  <Td isNumeric><Text fontSize="xs" color="gray.500">{item.unit_cost == null ? "" : formatMoney(item.unit_cost)}</Text></Td>
                  <Td>
                    <Switch aria-label={`Active: ${item.name}`} isChecked={item.active} onChange={() => toggleActive.mutate(item)} isDisabled={toggleActive.isPending} />
                  </Td>
                  <Td><Button size="xs" variant="ghost" onClick={() => setEditing(item)}>Edit</Button></Td>
                </Tr>
              ))}
              {items.isSuccess && !items.data.length && (
                <Tr><Td colSpan={7}><Text color="gray.500">{showInactive ? "No inactive items." : "No items yet."}</Text></Td></Tr>
              )}
              {items.isError && <Tr><Td colSpan={7}><Text color="red.600">{plainError(items.error)}</Text></Td></Tr>}
            </Tbody>
          </Table>
        </Box>
      </Stack>
      {editing && (
        <CatalogItemDrawer
          key={editing === "new" ? "new" : editing.id}
          item={editing === "new" ? null : editing}
          onClose={() => setEditing(null)}
          onSaved={() => { setEditing(null); refresh(); }}
        />
      )}
    </Box>
  );
}

type ItemForm = {
  name: string;
  sku: string;
  description: string;
  kind: ItemKind;
  billing: Billing;
  unit: string;
  unit_price: string;
  unit_cost: string;
  default_term_months: string;
  taxable: boolean;
  deposit_included: boolean;
  active: boolean;
};

function toForm(item: CatalogItem | null): ItemForm {
  return {
    name: item?.name ?? "",
    sku: item?.sku ?? "",
    description: item?.description ?? "",
    kind: item?.kind ?? "recurring_service",
    billing: item?.billing ?? "monthly",
    unit: item?.unit ?? "each",
    unit_price: item ? String(item.unit_price) : "",
    unit_cost: item?.unit_cost == null ? "" : String(item.unit_cost),
    default_term_months: item?.default_term_months == null ? "" : String(item.default_term_months),
    taxable: item?.taxable ?? false,
    deposit_included: item?.deposit_included ?? true,
    active: item?.active ?? true,
  };
}

function toPayload(form: ItemForm): CatalogItemCreate {
  return {
    name: form.name.trim(),
    sku: form.sku.trim() || null,
    description: form.description,
    kind: form.kind,
    billing: form.billing,
    unit: form.unit.trim() || "each",
    unit_price: Number(form.unit_price),
    unit_cost: numberOrNull(form.unit_cost),
    default_term_months: numberOrNull(form.default_term_months),
    taxable: form.taxable,
    deposit_included: form.deposit_included,
    active: form.active,
  };
}

function CatalogItemDrawer({ item, onClose, onSaved }: { item: CatalogItem | null; onClose: () => void; onSaved: () => void }) {
  const id = useId();
  const toast = useToast();
  const [initial] = useState(() => toForm(item));
  const [form, setForm] = useState(initial);
  const [showMore, setShowMore] = useState(false);
  const patch = (changes: Partial<ItemForm>) => setForm((current) => ({ ...current, ...changes }));
  const setKind = (kind: ItemKind) => {
    const billings = allowedBillings(kind);
    patch({ kind, billing: billings.includes(form.billing) ? form.billing : billings[0] });
  };
  const save = useMutation({
    mutationFn: async () => {
      if (!item) return api.createCatalogItem(toPayload(form));
      const changes = changedFields(toPayload(initial), toPayload(form));
      return Object.keys(changes).length ? api.updateCatalogItem(item.id, changes) : item;
    },
    onSuccess: () => {
      toast({ status: "success", title: item ? "Item saved" : "Item created" });
      onSaved();
    },
  });
  const remove = useMutation({
    mutationFn: () => api.deleteCatalogItem((item as CatalogItem).id),
    onSuccess: () => {
      toast({ status: "success", title: "Item deleted" });
      onSaved();
    },
  });
  const error = save.error ?? remove.error;
  const canSave = form.name.trim() !== "" && form.unit_price.trim() !== "";

  return (
    <Drawer isOpen placement="right" size="md" onClose={onClose}>
      <DrawerOverlay />
      <DrawerContent>
        <DrawerCloseButton />
        <DrawerHeader>{item ? `Edit: ${item.name}` : "New catalog item"}</DrawerHeader>
        <DrawerBody>
          <Stack spacing={4}>
            <FormControl isRequired>
              <FormLabel>Name</FormLabel>
              <Input value={form.name} onChange={(event) => patch({ name: event.target.value })} />
            </FormControl>
            <HStack align="start">
              <FormControl>
                <FormLabel htmlFor={`${id}-kind`}>Kind</FormLabel>
                <select id={`${id}-kind`} className="select" value={form.kind} onChange={(event) => setKind(event.target.value as ItemKind)}>
                  {ITEM_KINDS.map((entry) => <option key={entry.value} value={entry.value}>{entry.label}</option>)}
                </select>
              </FormControl>
              <FormControl>
                <FormLabel htmlFor={`${id}-billing`}>Billing</FormLabel>
                <select id={`${id}-billing`} className="select" value={form.billing} onChange={(event) => patch({ billing: event.target.value as Billing })}>
                  {allowedBillings(form.kind).map((billing) => <option key={billing} value={billing}>{billingLabel(billing)}</option>)}
                </select>
              </FormControl>
            </HStack>
            <HStack align="start">
              <FormControl isRequired>
                <FormLabel>Price ($)</FormLabel>
                <Input type="number" min={0} step="0.01" value={form.unit_price} onChange={(event) => patch({ unit_price: event.target.value })} />
              </FormControl>
              <FormControl>
                <FormLabel>Unit</FormLabel>
                <Input value={form.unit} onChange={(event) => patch({ unit: event.target.value })} placeholder="each, seat, device" />
              </FormControl>
            </HStack>
            <FormControl>
              <FormLabel>Description</FormLabel>
              <Textarea rows={2} value={form.description} onChange={(event) => patch({ description: event.target.value })} />
            </FormControl>
            <FormControl display="flex" alignItems="center" gap={3}>
              <FormLabel mb={0}>Active</FormLabel>
              <Switch isChecked={form.active} onChange={(event) => patch({ active: event.target.checked })} />
            </FormControl>
            <Button variant="link" size="sm" alignSelf="start" onClick={() => setShowMore((open) => !open)}>
              {showMore ? "Fewer options" : "More options"}
            </Button>
            {showMore && (
              <Stack spacing={3} pl={3} borderLeftWidth="2px" borderColor="gray.100">
                <HStack align="start">
                  <FormControl>
                    <FormLabel>SKU</FormLabel>
                    <Input value={form.sku} onChange={(event) => patch({ sku: event.target.value })} />
                  </FormControl>
                  <FormControl>
                    <FormLabel>Default term (months)</FormLabel>
                    <Input type="number" min={1} max={120} value={form.default_term_months} onChange={(event) => patch({ default_term_months: event.target.value })} />
                  </FormControl>
                </HStack>
                <FormControl>
                  <FormLabel color="gray.500">Internal cost per unit ($)</FormLabel>
                  <Input type="number" min={0} step="0.01" value={form.unit_cost} onChange={(event) => patch({ unit_cost: event.target.value })} />
                  <FormHelperText>Internal only; never printed.</FormHelperText>
                </FormControl>
                <HStack spacing={6} flexWrap="wrap">
                  <Checkbox isChecked={form.taxable} onChange={(event) => patch({ taxable: event.target.checked })}>Taxable</Checkbox>
                  <Checkbox isChecked={form.deposit_included} onChange={(event) => patch({ deposit_included: event.target.checked })}>Counts toward the deposit</Checkbox>
                </HStack>
              </Stack>
            )}
            {error && <Text color="red.600" fontSize="sm" role="alert">{plainError(error)}</Text>}
          </Stack>
        </DrawerBody>
        <DrawerFooter justifyContent="space-between">
          {item ? (
            <Button colorScheme="red" variant="outline" isLoading={remove.isPending}
              onClick={() => { if (window.confirm(`Delete "${item.name}"? Lines already on proposals keep their own copy.`)) remove.mutate(); }}>
              Delete
            </Button>
          ) : <span />}
          <HStack>
            <Button variant="ghost" onClick={onClose}>Cancel</Button>
            <Button colorScheme="blue" onClick={() => save.mutate()} isDisabled={!canSave} isLoading={save.isPending}>
              {item ? "Save Changes" : "Create Item"}
            </Button>
          </HStack>
        </DrawerFooter>
      </DrawerContent>
    </Drawer>
  );
}
