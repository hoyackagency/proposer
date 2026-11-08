import { useEffect, useMemo, useState } from "react";
import { Box, Button, Checkbox, Code, FormControl, FormLabel, Heading, Input, Stack, Text, useToast } from "@chakra-ui/react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api, errorDetail, HttpError, ModelBindingRow, ModelFields, ModelRotationRequest } from "./api/client";

const EMPTY: ModelFields = { model: "", provider: "", base_url: "", reasoning_effort: "" };
/** How often the screen asks for the rotation's status. */
export const POLL_MS = 2000;
/** After this long without a final answer the screen stops asking and points at the host watcher. */
// Above the watcher unit's TimeoutStartSec=1500 (an apply and its rollback, 600 s each).
export const GIVE_UP_MS = 30 * 60 * 1000;
const WATCHER_STATUS = "systemctl --user status proposer-model-rotation.path";
const HINTS: Record<string, string> = {
  queued: "Waiting for the Hermes host to pick up the request.",
  running: "Applying on the Hermes host. The gateway restarts.",
};

type Progress = { label: "queued" | "running" | "done" | "failed"; message: string };

function fieldsOf(row: ModelBindingRow): ModelFields {
  return { ...row.effective };
}

export function ModelsReview() {
  const toast = useToast();
  const queryClient = useQueryClient();
  const bindings = useQuery({ queryKey: ["model-bindings"], queryFn: api.modelBindings });
  const [selected, setSelected] = useState<string[]>([]);
  const [form, setForm] = useState<ModelFields>(EMPTY);
  const [pendingId, setPendingId] = useState<string | null>(null);
  const [progress, setProgress] = useState<Progress | null>(null);
  const [hostSilent, setHostSilent] = useState(false);

  const rows = bindings.data?.profiles ?? [];
  const writing = rows.filter((row) => row.section === "writing");
  const panel = rows.filter((row) => row.section === "panel");
  const selectedRows = useMemo(() => rows.filter((row) => selected.includes(row.name)), [rows, selected]);

  useEffect(() => {
    if (selectedRows.length !== 1) return;
    setForm(fieldsOf(selectedRows[0]));
  }, [selectedRows]);

  // Ask now, then every POLL_MS, until the host gives a final answer or GIVE_UP_MS passes.
  useEffect(() => {
    if (!pendingId) return;
    const startedAt = Date.now();
    let stopped = false;
    let timer: ReturnType<typeof setTimeout> | undefined;
    const finish = (next: Progress) => {
      setProgress(next);
      setPendingId(null);
    };
    const poll = async () => {
      if (stopped) return;
      if (Date.now() - startedAt >= GIVE_UP_MS) {
        setHostSilent(true);
        setPendingId(null);
        return;
      }
      try {
        const answer = await api.modelRotationStatus(pendingId);
        if (stopped) return;
        if (answer.state === "done") {
          finish({ label: answer.ok ? "done" : "failed", message: answer.message });
          if (answer.ok) {
            void queryClient.invalidateQueries({ queryKey: ["model-bindings"] });
            // A custom rotation can change which preset is active and what each preset would change.
            void queryClient.invalidateQueries({ queryKey: ["model-presets"] });
            toast({ status: "success", title: "Model rotated", description: answer.message });
          } else {
            toast({ status: "error", title: "Could not rotate the model", description: answer.message });
          }
          return;
        }
        setProgress({ label: answer.state, message: "" });
      } catch (error) {
        if (stopped) return;
        if (error instanceof HttpError && error.status === 404) {
          finish({ label: "failed", message: errorDetail(error) });
          return;
        }
        // Anything else (a restart, a dropped connection) is transient: keep asking until GIVE_UP_MS.
      }
      timer = setTimeout(poll, POLL_MS);
    };
    void poll();
    return () => {
      stopped = true;
      if (timer) clearTimeout(timer);
    };
  }, [pendingId, queryClient, toast]);

  const toggle = (name: string) => {
    setSelected((current) => (current.includes(name) ? current.filter((item) => item !== name) : [...current, name]));
  };

  const save = useMutation({
    mutationFn: () =>
      api.rotateModels({
        profiles: selected,
        model: form.model.trim(),
        provider: form.provider.trim(),
        base_url: form.base_url.trim(),
        reasoning_effort: form.reasoning_effort.trim(),
      }),
    onMutate: () => {
      setHostSilent(false);
      setProgress(null);
    },
    onSuccess: (body: ModelRotationRequest) => {
      setProgress({ label: "queued", message: "" });
      setPendingId(body.id);
      if (body.warnings?.length) {
        toast({ status: "warning", title: "Rotation queued with a warning", description: body.warnings.join("; ") });
      }
    },
    onError: (error) => {
      setProgress({ label: "failed", message: errorDetail(error) });
      toast({ status: "error", title: "Could not rotate the model", description: errorDetail(error) });
    },
  });

  const ready = Boolean(form.model.trim() && form.provider.trim() && form.base_url.trim() && form.reasoning_effort.trim() && selected.length);
  const busy = save.isPending || pendingId !== null;

  return (
    <Stack spacing={4}>
      <Box>
        <Heading size="md">Models & review</Heading>
        <Text color="gray.600" mt={1}>
          Each row is one Hermes profile. Choose the rows, set the model, and rotate. Unselected profiles stay as they are.
          The Hermes host applies the rotation and restarts the gateway, and only when that provider's credentials are already saved.
          The sixteen seats below are the adversarial review panel.
        </Text>
      </Box>
      {bindings.isError && <Text color="orange.800">{errorDetail(bindings.error)}</Text>}
      {bindings.isLoading && <Text color="gray.600">Loading profiles…</Text>}
      {writing.length > 0 && <BindingTable title="Writing and art" rows={writing} selected={selected} onToggle={toggle} />}
      {panel.length > 0 && <BindingTable title="Adversarial review panel" rows={panel} selected={selected} onToggle={toggle} />}
      <Stack spacing={3} maxW="720px">
        <Text fontWeight="600">{selected.length ? `${selected.length} selected` : "Select profiles to set one model on them"}</Text>
        <FormControl>
          <FormLabel>Model</FormLabel>
          <Input value={form.model} onChange={(event) => setForm((current) => ({ ...current, model: event.target.value }))} />
        </FormControl>
        <FormControl>
          <FormLabel>Provider</FormLabel>
          <Input value={form.provider} onChange={(event) => setForm((current) => ({ ...current, provider: event.target.value }))} />
        </FormControl>
        <FormControl>
          <FormLabel>Base URL</FormLabel>
          <Input value={form.base_url} onChange={(event) => setForm((current) => ({ ...current, base_url: event.target.value }))} />
        </FormControl>
        <FormControl>
          <FormLabel>Reasoning effort</FormLabel>
          <Input value={form.reasoning_effort} onChange={(event) => setForm((current) => ({ ...current, reasoning_effort: event.target.value }))} />
        </FormControl>
        <Button alignSelf="start" colorScheme="blue" onClick={() => save.mutate()} isDisabled={!ready || busy} isLoading={save.isPending}>
          Rotate selected
        </Button>
      </Stack>
      {progress && (
        <Box role="status" aria-label="Rotation progress">
          <Text fontWeight="600">Rotation {progress.label}</Text>
          {HINTS[progress.label] && <Text color="gray.600" fontSize="sm">{HINTS[progress.label]}</Text>}
          {progress.message && (
            <Text color={progress.label === "failed" ? "orange.800" : "gray.600"} fontSize="sm">{progress.message}</Text>
          )}
        </Box>
      )}
      {hostSilent && (
        <Text color="orange.800">
          The Hermes host has not answered. Check <Code>{WATCHER_STATUS}</Code>
        </Text>
      )}
    </Stack>
  );
}

function BindingTable({ title, rows, selected, onToggle }: { title: string; rows: ModelBindingRow[]; selected: string[]; onToggle: (name: string) => void }) {
  return (
    <Stack spacing={2}>
      <Heading size="sm">{title}</Heading>
      <Box overflowX="auto">
        <table style={{ width: "100%", borderCollapse: "collapse", minWidth: 760 }}>
          <thead>
            <tr>
              {["", "Job", "Profile", "Gateway model", "Saved override", "Effective"].map((heading) => (
                <th key={heading || "select"} scope="col" style={{ textAlign: "left", padding: 8 }}>{heading}</th>
              ))}
            </tr>
          </thead>
          <tbody>
            {rows.map((row) => {
              const differs = row.manifest_model && row.manifest_model !== row.effective.model;
              return (
                <tr key={row.name}>
                  <td style={{ padding: 8 }}>
                    <Checkbox isChecked={selected.includes(row.name)} onChange={() => onToggle(row.name)} aria-label={`Select ${row.job}`} />
                  </td>
                  <td style={{ padding: 8 }}>{row.job}</td>
                  <td style={{ padding: 8 }}><Text as="span" fontSize="sm" color="gray.600">{row.name}</Text></td>
                  <td style={{ padding: 8 }}>{row.manifest_model ?? "not attested"}{differs ? " · differs" : ""}</td>
                  <td style={{ padding: 8 }}>{row.override?.model ?? "—"}</td>
                  <td style={{ padding: 8 }}>{row.effective.model} · {row.effective.provider} · {row.effective.reasoning_effort}</td>
                </tr>
              );
            })}
          </tbody>
        </table>
      </Box>
    </Stack>
  );
}
