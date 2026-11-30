import { surveillanceData } from "../../lib/surveillance-data.ts";
import { localizedDiseaseName } from "../../utils/diseaseNames";

export interface SourceSeriesMetadata {
  series_code?: string;
  selection_key?: string;
  source_series_code?: string;
  source_system?: string;
  source_label?: string;
  metric_type?: string | null;
  observation_kind?: string | null;
  reporting_basis?: string | null;
  time_basis?: string | null;
  temporal_granularity?: string;
  unit?: string;
  geography_key?: string;
  dimension_key?: string;
  dimensions?: Record<string, string | number | boolean | null>;
  mapping_relation?: string;
  comparability?: string | null;
  aggregation_policy?: string;
  availability_status?: string;
  missing_value_policy?: string;
  definition_version?: string | null;
  case_definition?: string;
  case_definition_uri?: string;
  valid_from?: string | null;
  valid_to?: string | null;
  definition_effective_from?: string | null;
  definition_effective_to?: string | null;
  comparability_break?: unknown;
  observation_count?: number;
  total_value?: number | null;
  dates?: string[];
  values?: (number | null)[];
  quality_statuses?: string[];
  point_quality_statuses?: string[];
  provisional_from?: string | null;
  latest_quality_status?: string | null;
  incidence_rates?: (number | null)[];
  incidence_sources?: (string | null)[];
  population_values?: (number | null)[];
  population_sources?: (string | null)[];
  has_incidence_rates?: boolean;
  period_starts?: (string | null)[];
  period_ends_exclusive?: (string | null)[];
  calendar?: string | null;
}

export interface OfficialAnnualCases {
  year: number;
  cases: number | null;
  as_of: string;
  start: string;
  end_exclusive: string;
}

export interface CountryDatasetSeriesEntry {
  snapshot_version?: string;
  recorded_at_as_of?: string | null;
  recorded_history_complete?: boolean | null;
  disease_id: string;
  name_en: string;
  name_zh: string;
  name_fr?: string;
  category?: string;
  slug?: string;
  dates: string[];
  cases: (number | null)[];
  weekly_equiv_cases: (number | null)[];
  deaths: (number | null)[];
  incidence_rates: (number | null)[];
  incidence_sources?: (string | null)[];
  point_granularities?: (string | null)[];
  point_series_codes?: (string | null)[];
  point_data_layers?: (string | null)[];
  official_annual_cases?: OfficialAnnualCases[];
  point_quality_statuses?: string[];
  period_starts?: (string | null)[];
  period_ends_exclusive?: (string | null)[];
  calendar?: string | null;
  total_cases: number | null;
  total_deaths?: number | null;
  latest_cases?: number | null;
  latest_deaths?: number | null;
  provisional_from?: string | null;
  metric_type?: string | null;
  reporting_basis?: string | null;
  time_basis?: string | null;
  comparability?: string | null;
  aggregation_policy?: string;
  definition_version?: string | null;
  incidence_rate?: number | null;
  mortality_rate?: number | null;
  data_layer?: string;
  projection_policy?: string;
  loss_risk?: string | null;
  period_granularity?: string | null;
  period_granularity_basis?: "source" | "date_pattern" | "unknown";
  available_series_count?: number;
  coverage_status?: string | null;
  selected_series_codes?: string[];
  metric_layers?: Record<string, string>;
  source_series?: SourceSeriesMetadata[];
}

export interface CountryDatasetHeatmap {
  diseases: string[];
  disease_labels: string[];
  months: string[];
  z: (number | null)[][];
}

export interface CountryDataset {
  disease_series?: Record<string, CountryDatasetSeriesEntry>;
  heatmap?: CountryDatasetHeatmap | null;
}

export type SourceSeriesObservations = Record<string, SourceSeriesMetadata[]>;

export function decodeCompactIncidence(
  pointCount: number,
  entry: { ri?: number[]; rv?: number[]; rs?: Array<number | null> },
  sourceLabels: string[],
) {
  const rates = new Array<number | null>(pointCount).fill(null);
  const sources = new Array<string | null>(pointCount).fill(null);
  (entry.ri ?? []).forEach((pointIndex, sparseIndex) => {
    if (pointIndex < 0 || pointIndex >= pointCount) return;
    rates[pointIndex] = entry.rv?.[sparseIndex] ?? null;
    const sourceCode = entry.rs?.[sparseIndex];
    sources[pointIndex] = sourceCode == null ? null : (sourceLabels[sourceCode] ?? null);
  });
  return { rates, sources };
}

interface CountrySourceSeriesDataset {
  v: number;
  series?: SourceSeriesObservations;
}

interface CompactCountryDatasetSeriesEntry {
  id: string;
  en: string;
  zh: string;
  fr?: string;
  cat?: string;
  slug?: string;
  tc?: number | null;
  td?: number | null;
  lc?: number | null;
  ld?: number | null;
  x: number[];
  c: (number | null)[];
  w: (number | null)[];
  d: (number | null)[];
  pf?: string | null;
  mt?: string | null;
  rb?: string | null;
  tb?: string | null;
  cmp?: string | null;
  dv?: string | null;
  ri?: number[];
  rv?: number[];
  rs?: Array<number | null>;
  point_granularities?: (string | null)[];
  point_series_codes?: (string | null)[];
  point_data_layers?: (string | null)[];
  official_annual_cases?: OfficialAnnualCases[];
  data_layer?: string;
  projection_policy?: string;
  loss_risk?: string | null;
  period_granularity?: string | null;
  period_granularity_basis?: "source" | "date_pattern" | "unknown";
  available_series_count?: number;
  coverage_status?: string | null;
  selected_series_codes?: string[];
  metric_layers?: Record<string, string>;
  source_series?: SourceSeriesMetadata[];
}

interface CompactCountryDataset {
  v: number;
  meta?: { recorded_at_as_of?: string | null; recorded_history_complete?: boolean | null };
  dates: string[];
  sources?: string[];
  series: CompactCountryDatasetSeriesEntry[];
  heatmap?: {
    months: string[];
    disease_ids: string[];
    z: (number | null)[][];
  } | null;
}

const cache = new Map<string, Promise<CountryDataset>>();
const sourceSeriesCache = new Map<string, Promise<SourceSeriesObservations>>();
const DEFAULT_REQUEST_TIMEOUT_MS = 15_000;

function isCompactCountryDataset(
  value: unknown,
): value is CompactCountryDataset {
  if (!value || typeof value !== "object") return false;
  const candidate = value as Partial<CompactCountryDataset>;
  return (
    candidate.v === 1 &&
    Array.isArray(candidate.dates) &&
    Array.isArray(candidate.series)
  );
}

// An empty canonical projection can retain narrower, non-additive source
// observations. Its empty-sum placeholder is not a reported national zero.
export function canonicalTotal(values: (number | null)[] | undefined, total: number | null | undefined): number | null {
  return values?.some(value => value != null && Number.isFinite(value))
    && total != null && Number.isFinite(total) ? total : null;
}

function normalizeCountryDataset(
  raw: CountryDataset | CompactCountryDataset,
): CountryDataset {
  if (!isCompactCountryDataset(raw)) {
    if (!raw.disease_series) return raw;
    return {
      ...raw,
      disease_series: Object.fromEntries(
        Object.entries(raw.disease_series).map(([id, entry]) => [
          id,
          {
            ...entry,
            total_cases: canonicalTotal(entry.cases, entry.total_cases),
            total_deaths: canonicalTotal(entry.deaths, entry.total_deaths),
            recorded_at_as_of: entry.recorded_at_as_of ?? null,
            recorded_history_complete: entry.recorded_history_complete ?? null,
            name_fr: localizedDiseaseName(
              { ...entry, disease_id: entry.disease_id ?? id },
              "fr",
            ),
          },
        ]),
      ),
    };
  }

  const sourceLabels = raw.sources ?? [];
  const diseaseSeries = Object.fromEntries(
    raw.series.map((entry) => {
      const dates = entry.x.map((index) => raw.dates[index] ?? "");
      const { rates: incidenceRates, sources: incidenceSources } =
        decodeCompactIncidence(dates.length, entry, sourceLabels);

      return [
        entry.id,
        {
          disease_id: entry.id,
          name_en: entry.en,
          name_zh: entry.zh,
          name_fr: localizedDiseaseName(
            {
              disease_id: entry.id,
              slug: entry.slug,
              name_en: entry.en,
              name_zh: entry.zh,
              name_fr: entry.fr,
            },
            "fr",
          ),
          category: entry.cat,
          slug: entry.slug,
          dates,
          cases: entry.c ?? [],
          weekly_equiv_cases: entry.w ?? [],
          deaths: entry.d ?? [],
          incidence_rates: incidenceRates,
          incidence_sources: incidenceSources,
          point_granularities: entry.point_granularities ?? [],
          point_series_codes: entry.point_series_codes ?? [],
          point_data_layers: entry.point_data_layers ?? [],
          official_annual_cases: entry.official_annual_cases,
          total_cases: canonicalTotal(entry.c, entry.tc),
          total_deaths: canonicalTotal(entry.d, entry.td),
          latest_cases: entry.lc ?? null,
          latest_deaths: entry.ld ?? null,
          provisional_from: entry.pf,
          metric_type: entry.mt,
          reporting_basis: entry.rb,
          time_basis: entry.tb,
          comparability: entry.cmp,
          definition_version: entry.dv,
          data_layer: entry.data_layer,
          projection_policy: entry.projection_policy,
          loss_risk: entry.loss_risk,
          period_granularity: entry.period_granularity,
          period_granularity_basis: entry.period_granularity_basis,
          available_series_count: entry.available_series_count ?? 0,
          coverage_status: entry.coverage_status,
          selected_series_codes: entry.selected_series_codes ?? [],
          metric_layers: entry.metric_layers ?? {},
          source_series: entry.source_series ?? [],
          recorded_at_as_of: raw.meta?.recorded_at_as_of ?? null,
          recorded_history_complete: raw.meta?.recorded_history_complete ?? null,
        } satisfies CountryDatasetSeriesEntry,
      ];
    }),
  );

  const heatmap = raw.heatmap
    ? {
        diseases: raw.heatmap.disease_ids ?? [],
        disease_labels: (raw.heatmap.disease_ids ?? []).map(
          (id) => diseaseSeries[id]?.name_en ?? id,
        ),
        months: raw.heatmap.months ?? [],
        z: raw.heatmap.z ?? [],
      }
    : null;

  return {
    disease_series: diseaseSeries,
    heatmap,
  };
}

interface LoadCountryDatasetOptions {
  timeoutMs?: number;
}

export function invalidateCountryDataset(dataUrl: string) {
  cache.delete(dataUrl);
}

export function loadCountrySourceSeries(
  dataUrl?: string | null,
  { timeoutMs = DEFAULT_REQUEST_TIMEOUT_MS }: LoadCountryDatasetOptions = {},
): Promise<SourceSeriesObservations> {
  if (!dataUrl) return Promise.resolve({});

  const cached = sourceSeriesCache.get(dataUrl);
  if (cached) return cached;

  const controller = new AbortController();
  const timeoutId = globalThis.setTimeout(() => controller.abort(), timeoutMs);
  const request = surveillanceData.read<CountrySourceSeriesDataset>(dataUrl, { signal: controller.signal, retain: false })
    .then((raw) => {
      return raw?.v === 1 && raw.series && typeof raw.series === "object"
        ? raw.series
        : {};
    })
    .catch((error) => {
      if (sourceSeriesCache.get(dataUrl) === request) sourceSeriesCache.delete(dataUrl);
      throw error;
    })
    .finally(() => globalThis.clearTimeout(timeoutId));

  sourceSeriesCache.set(dataUrl, request);
  return request;
}

export function loadCountryDataset(
  dataUrl?: string | null,
  { timeoutMs = DEFAULT_REQUEST_TIMEOUT_MS }: LoadCountryDatasetOptions = {},
): Promise<CountryDataset> {
  if (!dataUrl) {
    return Promise.resolve({});
  }

  const cached = cache.get(dataUrl);
  if (cached) return cached;

  const controller = new AbortController();
  const timeoutId = globalThis.setTimeout(() => controller.abort(), timeoutMs);
  const request = surveillanceData.read<CountryDataset | CompactCountryDataset>(dataUrl, { signal: controller.signal, retain: false })
    .then((raw) => {
      return normalizeCountryDataset(
        raw as CountryDataset | CompactCountryDataset,
      );
    })
    .catch((error) => {
      if (cache.get(dataUrl) === request) cache.delete(dataUrl);
      throw error;
    })
    .finally(() => globalThis.clearTimeout(timeoutId));

  cache.set(dataUrl, request);
  return request;
}
