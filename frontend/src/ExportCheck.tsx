// frontend/src/ExportCheck.tsx
import { Badge, Box, Button, HStack, Modal, ModalBody, ModalCloseButton, ModalContent, ModalFooter, ModalHeader, ModalOverlay, Stack, Text } from "@chakra-ui/react";
import { useEffect, useState } from "react";
import { CheckFinding, CheckReport, LayoutLeft, LayoutReport } from "./api/client";
import { valueLabel } from "./labels";

const GROUPS: Array<["block" | "warn", string, string]> = [["block", "Blocking", "red"], ["warn", "Warnings", "orange"]];
const LEFT_SCOPES: Array<[NonNullable<LayoutLeft["scope"]>, string]> = [
  ["body", "Body"], ["front_matter", "Front matter (reported, not repaired)"], ["contract", "Contract (reported, not repaired)"],
];
const KIT_COLORS: Record<LayoutReport["kit_state"], string> = { ready: "green", stale: "orange", failed: "red", absent: "gray", running: "blue" };

// The layout report of a PDF export (spec §5.6): the kit state and the counts, the pages left under 75% with the reason, the
// repairs made, and the client-facing wording the pass placed, which the owner reads before sending.
export function LayoutReportBlock({ layout }: { layout?: LayoutReport | null }) {
  if (!layout) return null;
  return (
    <Box borderWidth="1px" borderColor="gray.200" borderRadius="md" p={2}>
      <HStack spacing={2} wrap="wrap">
        <Badge colorScheme={KIT_COLORS[layout.kit_state]}>Layout kit {valueLabel(layout.kit_state).toLowerCase()}</Badge>
        <Text fontSize="xs" color="gray.600">
          {layout.renders} renders · {layout.pages.length} pages · {layout.repairs.length} repairs · {layout.left.length} pages left under 75%
        </Text>
      </HStack>
      {layout.note && <Text fontSize="xs" color="orange.600" mt={1}>{layout.note}</Text>}
      {LEFT_SCOPES.map(([scope, label]) => {
        const rows = layout.left.filter((left) => (left.scope ?? "body") === scope);
        if (!rows.length) return null;
        return (
          <Box key={scope} mt={1}>
            <Text fontSize="xs" fontWeight="600">{label}</Text>
            <Stack spacing={0} pl={2}>
              {rows.map((left) => (
                <Text key={left.page} fontSize="xs" color="gray.700">p{left.page} {Math.round(left.fill * 100)}% — {left.reason}</Text>
              ))}
            </Stack>
          </Box>
        );
      })}
      {layout.repairs.length > 0 && (
        <Stack spacing={0} mt={1}>
          {layout.repairs.map((repair, index) => (
            <Text key={`${repair.page}-${repair.rung}-${index}`} fontSize="xs" color="gray.700">p{repair.page} {repair.section}: {repair.rung} — {repair.detail}</Text>
          ))}
        </Stack>
      )}
      {layout.wording.length > 0 && (
        <Box mt={2}>
          <Text fontSize="xs" fontWeight="600">Wording placed (read before sending)</Text>
          <Stack spacing={1}>
            {layout.wording.map((item, index) => (
              <Text key={`${item.section}-${item.rung}-${index}`} fontSize="xs" fontFamily="mono">{item.section} · {item.rung}: “{item.text}”</Text>
            ))}
          </Stack>
        </Box>
      )}
    </Box>
  );
}

export function FindingsList({ findings }: { findings: CheckFinding[] }) {
  if (!findings.length) return <Text fontSize="sm" color="green.600">No problems found.</Text>;
  return (
    <Stack spacing={3}>
      {GROUPS.map(([severity, label, color]) => {
        const items = findings.filter((finding) => finding.severity === severity);
        if (!items.length) return null;
        return (
          <Box key={severity}>
            <Text fontWeight="600" mb={1}>{label} ({items.length})</Text>
            <Stack spacing={2}>
              {items.map((finding, index) => (
                <Box key={`${finding.id}-${index}`} borderLeftWidth="3px" borderColor={`${color}.400`} pl={2}>
                  <HStack spacing={2}>
                    <Badge colorScheme={color}>{finding.id}</Badge>
                    <Text fontSize="sm" color="gray.600">{finding.section}</Text>
                  </HStack>
                  <Text fontSize="sm">{finding.message}</Text>
                  {finding.excerpt && <Text fontSize="xs" fontFamily="mono" color="gray.600">“{finding.excerpt}”</Text>}
                </Box>
              ))}
            </Stack>
          </Box>
        );
      })}
    </Stack>
  );
}

export function ReportBadges({ report }: { report?: CheckReport | null }) {
  if (!report) return null;
  const warnings = report.findings.filter((finding) => finding.severity === "warn").length;
  return (
    <HStack spacing={2}>
      {report.forced && <Badge colorScheme="red">Forced</Badge>}
      {warnings > 0 && <Badge colorScheme="yellow">{warnings} warning{warnings === 1 ? "" : "s"}</Badge>}
    </HStack>
  );
}

export function DocumentChecks({ report }: { report?: CheckReport | null }) {
  const [open, setOpen] = useState(false);
  // A PDF's layout block shows even when the check found nothing, and is never behind "Show findings".
  if (!report || (!report.findings.length && !report.layout)) return null;
  return (
    <Box>
      {report.findings.length > 0 && (
        <HStack spacing={2}>
          <ReportBadges report={report} />
          <Button size="xs" variant="link" onClick={() => setOpen(!open)}>{open ? "Hide findings" : "Show findings"}</Button>
        </HStack>
      )}
      {report.layout && <Box mt={report.findings.length > 0 ? 2 : 0}><LayoutReportBlock layout={report.layout} /></Box>}
      {open && report.findings.length > 0 && <Box mt={2}><FindingsList findings={report.findings} /></Box>}
    </Box>
  );
}

export function BlockedExportModal({ report, onClose, onForce, isForcing }: { report: CheckReport | null; onClose: () => void; onForce: () => void; isForcing: boolean }) {
  const [confirming, setConfirming] = useState(false);
  // Every newly blocked export starts unconfirmed, so forcing always takes two deliberate clicks.
  useEffect(() => setConfirming(false), [report]);
  const close = () => {
    setConfirming(false);
    onClose();
  };
  return (
    <Modal isOpen={report !== null} onClose={close} size="xl" scrollBehavior="inside">
      <ModalOverlay />
      <ModalContent>
        <ModalHeader>Export blocked</ModalHeader>
        <ModalCloseButton />
        <ModalBody>
          <Text mb={3}>The export check found problems a client should not see. Fix them in the draft, or export anyway (the override is recorded on the document).</Text>
          {report && <FindingsList findings={report.findings} />}
        </ModalBody>
        <ModalFooter>
          <HStack spacing={3}>
            <Button onClick={close}>Fix first</Button>
            <Button colorScheme="red" variant={confirming ? "solid" : "outline"} isLoading={isForcing} onClick={() => (confirming ? onForce() : setConfirming(true))}>
              {confirming ? "Confirm: export anyway" : "Export anyway"}
            </Button>
          </HStack>
        </ModalFooter>
      </ModalContent>
    </Modal>
  );
}

export function CheckReportModal({ report, onClose }: { report: CheckReport | null; onClose: () => void }) {
  return (
    <Modal isOpen={report !== null} onClose={onClose} size="xl" scrollBehavior="inside">
      <ModalOverlay />
      <ModalContent>
        <ModalHeader>Export check ({report?.format})</ModalHeader>
        <ModalCloseButton />
        <ModalBody>
          {report && <FindingsList findings={report.findings} />}
          {report?.layout && <Box mt={4}><LayoutReportBlock layout={report.layout} /></Box>}
        </ModalBody>
        <ModalFooter><Button onClick={onClose}>Close</Button></ModalFooter>
      </ModalContent>
    </Modal>
  );
}
