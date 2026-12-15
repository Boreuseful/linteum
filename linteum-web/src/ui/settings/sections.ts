/**
 * Settings-sidebar helpers: which schema sections are editable generically and
 * how the sidebar search matches a section/field.
 */

import type {
  ConfigFieldSpec,
  ConfigFieldValue,
  ConfigSchema,
  ConfigSchemaSection,
} from "../../protocol/commands";
import {
  fieldDescription,
  fieldTitle,
  sectionTitle,
} from "../../state/configuration";
import type { Locale, Strings } from "../../strings";

/**
 * Sections not shown in the web settings sidebar:
 * - agent.profiles: dedicated Providers page;
 * - ui.*: TUI/client display preferences; the web owns theme/locale in its own
 *   General/Appearance pages.
 */
export const EXCLUDED_SECTIONS = new Set([
  "agent.profiles",
  "ui",
]);

/** The plugin runtime page owns this field; it is hidden from generic forms. */
export const EXCLUDED_FIELDS = new Set(["agent.plugins.allow"]);

/**
 * Web-only titles for schema sections whose server title collides with a
 * dedicated page. The Plugins page owns the catalogue; this section edits the
 * plugin runtime settings (dirs/limits/timeouts), not the plugin list.
 */
const SECTION_TITLE_OVERRIDES: Record<
  string,
  { title: string; title_i18n: Record<string, string> }
> = {
  "agent.plugins": {
    title: "插件设置",
    title_i18n: { en: "Plugin settings", "zh-CN": "插件设置" },
  },
  "agent.context": {
    title: "Context compaction",
    title_i18n: { en: "Context compaction", "zh-CN": "上下文压缩" },
  },
};

/** Display order for the context-compaction section. */
export const CONTEXT_FIELD_ORDER: readonly string[] = [
  "agent.context.policy",
  "agent.context.max_tokens",
  "agent.context.window_tokens",
  "agent.context.trigger_ratio",
  "agent.context.output_reserve_tokens",
  "agent.context.safety_margin_tokens",
  "agent.context.compact_to_tokens",
  "agent.context.keep_last_messages",
  "agent.context.tail_budget_tokens",
  "agent.context.tool_output_max_tokens",
  "agent.context.max_summary_tokens",
  "agent.context.summary_input_ratio",
  "agent.context.chunk_input_ratio",
  "agent.context.max_summary_chunks",
  "agent.context.allow_fallback",
  "agent.context.summary_profile",
];

/** Context fields collapsed behind the existing advanced toggle. */
export const CONTEXT_ADVANCED_FIELDS = new Set([
  "agent.context.safety_margin_tokens",
  "agent.context.tail_budget_tokens",
  "agent.context.summary_input_ratio",
  "agent.context.chunk_input_ratio",
  "agent.context.max_summary_chunks",
  "agent.context.summary_profile",
]);

function orderContextFields(fields: ConfigFieldSpec[]): ConfigFieldSpec[] {
  const rank = new Map(
    CONTEXT_FIELD_ORDER.map((key, index) => [key, index] as const),
  );
  return [...fields]
    .map((spec, index) => ({ spec, index }))
    .sort((left, right) => {
      const leftRank = rank.get(left.spec.key) ?? Number.MAX_SAFE_INTEGER;
      const rightRank = rank.get(right.spec.key) ?? Number.MAX_SAFE_INTEGER;
      return leftRank === rightRank
        ? left.index - right.index
        : leftRank - rightRank;
    })
    .map(({ spec }) => ({
      ...spec,
      advanced: spec.advanced || CONTEXT_ADVANCED_FIELDS.has(spec.key),
    }));
}

export const GROUP_KEYS: Record<string, keyof Strings["settings"]> = {
  agent: "configGroupAgent",
  gateway: "configGroupGateway",
  storage: "configGroupStorage",
  logging: "configGroupLogging",
};

export function groupOf(section: ConfigSchemaSection): string {
  return section.key.split(".", 1)[0];
}

export function groupLabel(
  group: string,
  strings: Strings,
): string {
  const key = GROUP_KEYS[group] ?? "configGroupOther";
  return strings.settings[key] as string;
}

/** All generically editable sections, in schema order, with fields filtered. */
export function buildConfigSections(
  schema: ConfigSchema | null,
): ConfigSchemaSection[] {
  return (schema?.sections ?? [])
    .filter((section) => !EXCLUDED_SECTIONS.has(section.key))
    .map((section) => {
      const override = SECTION_TITLE_OVERRIDES[section.key];
      const fields = section.fields.filter(
        (spec) => !EXCLUDED_FIELDS.has(spec.key),
      );
      return {
        ...section,
        ...(override
          ? {
              title: override.title,
              title_i18n: { ...section.title_i18n, ...override.title_i18n },
            }
          : {}),
        fields:
          section.key === "agent.context"
            ? orderContextFields(fields)
            : fields,
      };
    });
}

/** Sidebar search: section key/title or any field key/title/description. */
export function sectionMatches(
  section: ConfigSchemaSection,
  query: string,
  locale: Locale,
): boolean {
  const needle = query.trim().toLowerCase();
  if (!needle) return true;
  if (section.key.toLowerCase().includes(needle)) return true;
  if (sectionTitle(section, locale).toLowerCase().includes(needle)) return true;
  return section.fields.some((spec) =>
    spec.key.toLowerCase().includes(needle) ||
    fieldTitle(spec, locale).toLowerCase().includes(needle) ||
    fieldDescription(spec, locale).toLowerCase().includes(needle),
  );
}

/** Active-section search/source filter. */
export function fieldMatches(
  spec: ConfigFieldSpec,
  query: string,
  source: string,
  field: ConfigFieldValue | undefined,
  locale: Locale,
): boolean {
  if (source !== "all" && field?.source !== source) return false;
  const needle = query.trim().toLowerCase();
  if (!needle) return true;
  return (
    spec.key.toLowerCase().includes(needle) ||
    fieldTitle(spec, locale).toLowerCase().includes(needle) ||
    fieldDescription(spec, locale).toLowerCase().includes(needle)
  );
}
