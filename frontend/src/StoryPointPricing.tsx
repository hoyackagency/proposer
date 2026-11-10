import { Badge, Box, Heading, HStack, Stack, Table, Tbody, Td, Text, Th, Thead, Tr } from "@chakra-ui/react";
import type { StoryPointDeliveryBlock } from "./api/client";

type DecimalParts = { coefficient: bigint; scale: number };

function decimalParts(value: string | number): DecimalParts {
  const match = String(value).trim().match(/^([+-]?)(\d+)(?:\.(\d+))?(?:[eE]([+-]?\d+))?$/);
  if (!match) throw new Error(`Invalid decimal value: ${value}`);
  const [, sign, whole, fraction = "", exponentText = "0"] = match;
  const exponent = Number(exponentText);
  let coefficient = BigInt(`${whole}${fraction}`) * (sign === "-" ? -1n : 1n);
  let scale = fraction.length - exponent;
  if (scale < 0) {
    coefficient *= 10n ** BigInt(-scale);
    scale = 0;
  }
  return { coefficient, scale };
}

function aligned(left: DecimalParts, right: DecimalParts) {
  const scale = Math.max(left.scale, right.scale);
  return {
    left: left.coefficient * 10n ** BigInt(scale - left.scale),
    right: right.coefficient * 10n ** BigInt(scale - right.scale),
    scale,
  };
}

function formatDecimal({ coefficient, scale }: DecimalParts): string {
  const negative = coefficient < 0n;
  let digits = (negative ? -coefficient : coefficient).toString().padStart(scale + 1, "0");
  if (scale > 0) digits = `${digits.slice(0, -scale)}.${digits.slice(-scale)}`;
  const [whole, fraction] = digits.split(".");
  const trimmed = fraction ? `${whole}.${fraction.replace(/0+$/, "")}`.replace(/\.$/, "") : whole;
  return `${negative ? "-" : ""}${trimmed}`;
}

export function exactDecimalSum(values: Array<string | number>): string {
  return formatDecimal(values.reduce<DecimalParts>((total, value) => {
    const next = decimalParts(value);
    const pair = aligned(total, next);
    return { coefficient: pair.left + pair.right, scale: pair.scale };
  }, { coefficient: 0n, scale: 0 }));
}

export function exactDecimalProduct(left: string | number, right: string | number): string {
  const a = decimalParts(left);
  const b = decimalParts(right);
  return formatDecimal({ coefficient: a.coefficient * b.coefficient, scale: a.scale + b.scale });
}

export function exceedsBlockCap(hours: string | number, capHours: string | number): boolean {
  const pair = aligned(decimalParts(hours), decimalParts(capHours));
  return pair.left > pair.right;
}

export function StoryPointPricing({ blocks, capHours }: {
  blocks: StoryPointDeliveryBlock[] | undefined;
  capHours?: string | number | null;
}) {
  if (!blocks?.length) return null;
  const capped = capHours !== null && capHours !== undefined;
  return (
    <Stack spacing={4} data-testid="story-point-pricing">
      <Box>
        <Heading size="xs">Delivery-block detail</Heading>
        <Text fontSize="sm" color="gray.600">
          Hours are the reviewed task story points multiplied by each task's own hours-per-point rate. Supporting roles remain inside each block total.
        </Text>
      </Box>
      {blocks.map((block) => {
        const oversized = capped && exceedsBlockCap(block.hours, capHours);
        return (
          <Box key={block.id} borderWidth="1px" borderRadius="md" p={3} data-testid={`delivery-block-${block.id}`}>
            <Stack spacing={3}>
              <HStack justify="space-between" align="start" flexWrap="wrap">
                <Box>
                  <Heading size="xs">{block.id} — {block.title}</Heading>
                  <Text fontSize="sm" color="gray.600">{block.package_id} · {block.primary_role}</Text>
                </Box>
                {capped && (
                  <Badge colorScheme={oversized ? "red" : "green"}>
                    {oversized ? `Over ${capHours}-hour cap` : `Within ${capHours}-hour cap`}
                  </Badge>
                )}
              </HStack>
              <Text fontWeight="600">{block.story_points} story points · {block.hours} hours</Text>
              <Text fontSize="sm">Dependencies: {block.dependencies.length ? block.dependencies.join(", ") : "None"}</Text>
              <Box>
                <Text fontSize="sm" fontWeight="600">Block acceptance</Text>
                <Stack as="ul" pl={5} spacing={1}>
                  {block.acceptance_criteria.map((criterion) => (
                    <Text as="li" fontSize="sm" key={criterion.id}>
                      {criterion.id}: {criterion.statement} Verification: {criterion.verification}
                    </Text>
                  ))}
                </Stack>
              </Box>
              <Box overflowX="auto">
                <Table size="sm">
                  <Thead><Tr><Th>Jira task</Th><Th>Role</Th><Th isNumeric>Story points</Th><Th isNumeric>Hours / point</Th><Th isNumeric>Hours</Th></Tr></Thead>
                  <Tbody>
                    {block.tasks.map((task) => (
                      <Tr key={task.id}>
                        <Td>{task.id} — {task.title}</Td>
                        <Td>{task.primary_role}</Td>
                        <Td isNumeric>{task.story_points}</Td>
                        <Td isNumeric>{task.hours_per_story_point}</Td>
                        <Td isNumeric>{task.hours}</Td>
                      </Tr>
                    ))}
                  </Tbody>
                </Table>
              </Box>
              {block.tasks.map((task) => (
                <Box key={`${task.id}-detail`} borderLeftWidth="2px" borderColor="blue.200" pl={3}>
                  <Text fontSize="sm" fontWeight="600">{task.id} acceptance and rate evidence</Text>
                  <Text fontSize="sm">Dependencies: {task.dependencies.length ? task.dependencies.join(", ") : "None"}</Text>
                  <Stack as="ul" pl={5} spacing={1} mt={1}>
                    {task.acceptance_criteria.map((criterion) => (
                      <Text as="li" fontSize="sm" key={criterion.id}>
                        {criterion.id}: {criterion.statement} Verification: {criterion.verification}
                      </Text>
                    ))}
                  </Stack>
                  <Text fontSize="sm" mt={1}>{task.evidence_basis.status}: {task.evidence_basis.note}</Text>
                  {task.evidence_basis.sources.map((source) => (
                    <Text fontSize="xs" color="gray.600" key={`${source.source_id}-${source.locator}`}>
                      {source.title} · {source.locator} · {source.excerpt}
                    </Text>
                  ))}
                </Box>
              ))}
            </Stack>
          </Box>
        );
      })}
    </Stack>
  );
}
