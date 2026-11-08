import { useEffect, useState } from "react";
import { Badge, Box, Button, FormControl, FormLabel, Heading, Select, Stack, Text } from "@chakra-ui/react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { api, errorDetail, HttpError, ModelFields } from "./api/client";
import { GIVE_UP_MS, POLL_MS } from "./ModelsReview";

type Progress = { label: "queued" | "running" | "done" | "failed"; message: string };

const effort = (fields: ModelFields) => `${fields.model} · ${fields.reasoning_effort}`;

export function ModelPresets() {
  const queryClient = useQueryClient();
  const presets = useQuery({ queryKey: ["model-presets"], queryFn: api.modelPresets });
  const bindings = useQuery({ queryKey: ["model-bindings"], queryFn: api.modelBindings });
  const [choice, setChoice] = useState<string | null>(null);
  const [pendingId, setPendingId] = useState<string | null>(null);
  const [progress, setProgress] = useState<Progress | null>(null);
  const [submitting, setSubmitting] = useState(false);
  const [hostSilent, setHostSilent] = useState(false);

  const data = presets.data;
  const selectedName = choice ?? data?.active ?? data?.closest ?? "";
  const selected = data?.presets.find((preset) => preset.name === selectedName);
  const labelOf = (name: string) => data?.presets.find((preset) => preset.name === name)?.label ?? name;
  const jobOf = (profile: string) => bindings.data?.profiles.find((row) => row.name === profile)?.job ?? profile;
  const activeLabel = !data ? "" : data.active ? labelOf(data.active) : `Custom (closest: ${labelOf(data.closest)})`;

  // Same cadence as the rotation screen: ask now, then every POLL_MS, give up after GIVE_UP_MS.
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
            void queryClient.invalidateQueries({ queryKey: ["model-presets"] });
            void queryClient.invalidateQueries({ queryKey: ["model-bindings"] });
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
        // A restart or dropped connection is transient: keep asking until GIVE_UP_MS.
      }
      timer = setTimeout(poll, POLL_MS);
    };
    void poll();
    return () => {
      stopped = true;
      if (timer) clearTimeout(timer);
    };
  }, [pendingId, queryClient]);

  const apply = async () => {
    if (!selected) return;
    setHostSilent(false);
    setProgress(null);
    setSubmitting(true);
    try {
      const body = await api.applyPreset(selected.name);
      setProgress({ label: "queued", message: "" });
      setPendingId(body.id);
    } catch (error) {
      setProgress({ label: "failed", message: errorDetail(error) });
    } finally {
      setSubmitting(false);
    }
  };

  const busy = submitting || pendingId !== null;

  return (
    <Stack spacing={4}>
      <Box>
        <Heading size="md">Model presets</Heading>
        <Text color="gray.600" mt={1}>
          A preset sets every Hermes profile's model in one rotation. Individual profiles can still be changed below.
        </Text>
      </Box>
      {presets.isError && <Text color="orange.800">{errorDetail(presets.error)}</Text>}
      {presets.isLoading && <Text color="gray.600">Loading presets…</Text>}
      {data && (
        <>
          <Text>
            Active preset: <Badge data-testid="active-preset" colorScheme={data.active ? "green" : "orange"}>{activeLabel}</Badge>
          </Text>
          <Stack direction="row" align="end" spacing={3} maxW="520px">
            <FormControl>
              <FormLabel>Preset</FormLabel>
              <Select value={selectedName} onChange={(event) => setChoice(event.target.value)}>
                {data.presets.map((preset) => (
                  <option key={preset.name} value={preset.name}>{preset.label}</option>
                ))}
              </Select>
            </FormControl>
            <Button colorScheme="blue" onClick={apply} isDisabled={!selected || selected.name === data.active || busy} isLoading={submitting}>
              Apply
            </Button>
          </Stack>
          {selected && <Text color="gray.600" fontSize="sm">{selected.description}</Text>}
          <Heading size="sm">What Apply will change</Heading>
          {selected && selected.changes.length === 0 ? (
            <Text color="gray.600">No changes</Text>
          ) : (
            <Box overflowX="auto">
              <table style={{ width: "100%", borderCollapse: "collapse", minWidth: 560 }}>
                <thead>
                  <tr>
                    {["Job", "From", "To"].map((heading) => (
                      <th key={heading} scope="col" style={{ textAlign: "left", padding: 8 }}>{heading}</th>
                    ))}
                  </tr>
                </thead>
                <tbody>
                  {selected?.changes.map((change) => (
                    <tr key={change.profile}>
                      <td style={{ padding: 8 }}>{jobOf(change.profile)}</td>
                      <td style={{ padding: 8 }}>{effort(change.from)}</td>
                      <td style={{ padding: 8 }}>{effort(change.to)}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </Box>
          )}
        </>
      )}
      {progress && (
        <Box role="status" aria-label="Preset progress">
          <Text fontWeight="600">Preset {progress.label}</Text>
          {progress.message && (
            <Text color={progress.label === "failed" ? "orange.800" : "gray.600"} fontSize="sm">{progress.message}</Text>
          )}
        </Box>
      )}
      {hostSilent && <Text color="orange.800">The Hermes host has not answered. Check the model rotation watcher.</Text>}
    </Stack>
  );
}
