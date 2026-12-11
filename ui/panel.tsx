import {
  Alert,
  Card,
  Divider,
  EmptyState,
  Grid,
  ImagePreview,
  KeyValue,
  List,
  Page,
  Progress,
  RefreshButton,
  Stack,
  StatCard,
  StatusBadge,
  Text,
  Tip,
  Toolbar,
  ToolbarGroup,
} from "@neko/plugin-ui"
import type { PluginSurfaceProps, Tone } from "@neko/plugin-ui"

type EngineView = {
  state?: string
  state_label?: string
  state_text?: string
  download_progress?: number | null
  progress_phase?: string | null
  device_connected?: boolean
  device_resolution?: string
  error_code?: string | null
  boot_error?: string | null
}

type ScreenshotView = {
  captured_at?: string
  width?: number
  height?: number
  format?: string
  bytes?: number
  delivery?: string
  url?: string | null
  mime?: string | null
  pushed?: boolean
  summary?: string
}

type StageAnalysisView = {
  updated_at?: string
  stage?: string
  summary?: string
  tips?: string[]
  suggested_entry?: string | null
  ocr_ok?: boolean
  ocr_error_code?: string | null
}

type RoguelikeAdviceView = {
  updated_at?: string
  theme?: string
  operators_count?: number
  hope?: number | null
  layer?: number | null
  advice?: string[]
  summary?: string
}

type MemoryView = {
  last_stage?: string | null
  operators_ready?: boolean
  depot_ready?: boolean
  state?: string
}

type CompanionDashboardState = {
  service_ready?: boolean
  engine?: EngineView
  last_screenshot?: ScreenshotView | null
  stage_analysis?: StageAnalysisView | null
  roguelike_advice?: RoguelikeAdviceView | null
  memory?: MemoryView
}

type ArknightsConfigSection = {
  adb_address?: string
  adb_connect_config?: string
  use_env_proxy?: boolean
  max_inline_image_mb?: number
}

function engineTone(state: string | undefined): Tone {
  if (state === "ready" || state === "loaded") return "success"
  if (state === "downloading" || state === "verified" || state === "unpacked") return "info"
  if (state === "failed") return "danger"
  return "warning"
}

function formatSizeKb(bytes: number | undefined): string {
  if (typeof bytes !== "number" || bytes <= 0) return "-"
  return `${Math.max(1, Math.round(bytes / 1024))} KB`
}

export default function CompanionPanel(props: PluginSurfaceProps<CompanionDashboardState>) {
  const { t, state, config } = props
  const safeState = state || {}
  const engine = safeState.engine || {}
  const screenshot = safeState.last_screenshot || null
  const stage = safeState.stage_analysis || null
  const roguelike = safeState.roguelike_advice || null
  const memory = safeState.memory || {}

  const rawConfig = (config?.value || {}) as { arknights?: ArknightsConfigSection }
  const arknightsCfg = rawConfig.arknights || {}

  const stateLabel = engine.state_label || engine.state || "-"
  const deviceLabel = engine.device_connected
    ? (engine.device_resolution
        ? `${t("overview.deviceConnected")} (${engine.device_resolution})`
        : t("overview.deviceConnected"))
    : t("overview.deviceDisconnected")

  const progress =
    typeof engine.download_progress === "number" &&
    engine.download_progress >= 0 &&
    engine.download_progress < 100
      ? engine.download_progress
      : null

  const deliveryLabel =
    screenshot?.delivery === "upload"
      ? t("screenshot.deliveryUpload")
      : screenshot?.delivery === "inline"
        ? t("screenshot.deliveryInline")
        : t("screenshot.deliverySaved")

  const stageTips = Array.isArray(stage?.tips) ? stage.tips : []
  const roguelikeTips = Array.isArray(roguelike?.advice) ? roguelike.advice : []

  return (
    <Page title={t("panel.title")} subtitle={t("panel.subtitle")}>
      <Stack gap={16}>
        <Toolbar>
          <ToolbarGroup>
            <StatusBadge tone={engineTone(engine.state)} label={stateLabel} />
            <StatusBadge
              tone={engine.device_connected ? "success" : "default"}
              label={deviceLabel}
            />
          </ToolbarGroup>
          <ToolbarGroup>
            <RefreshButton label={t("actions.refresh")} tone="primary" />
          </ToolbarGroup>
        </Toolbar>

        <Card title={t("overview.cardTitle")}>
          <Stack gap={12}>
            <Grid cols={4} gap={12}>
              <StatCard label={t("overview.engineState")} value={stateLabel} />
              <StatCard label={t("overview.device")} value={deviceLabel} />
              <StatCard label={t("overview.lastStage")} value={memory.last_stage || "-"} />
              <StatCard label={t("overview.mode")} value={t("overview.modeReadonly")} />
            </Grid>

            {engine.state_text ? <Text>{engine.state_text}</Text> : null}

            {safeState.service_ready === false ? (
              <Alert tone="info" message={t("overview.serviceNotReady")} />
            ) : null}

            {progress !== null ? (
              <Progress label={t("overview.downloadProgress")} value={progress} />
            ) : null}

            {engine.error_code ? (
              <Alert
                tone="warning"
                message={t("overview.lastError", { code: engine.error_code })}
              />
            ) : null}

            {engine.boot_error ? (
              <Alert
                tone="danger"
                message={t("overview.bootError", { error: engine.boot_error })}
              />
            ) : null}
          </Stack>
        </Card>

        <Card title={t("screenshot.cardTitle")}>
          {screenshot ? (
            <Stack gap={12}>
              {screenshot.url ? (
                <ImagePreview
                  src={screenshot.url}
                  label={t("screenshot.preview")}
                  caption={screenshot.summary}
                  alt={t("screenshot.preview")}
                />
              ) : (
                <Alert tone="info" message={t("screenshot.inlineHint")} />
              )}
              <KeyValue
                items={[
                  {
                    key: "captured_at",
                    label: t("screenshot.capturedAt"),
                    value: screenshot.captured_at || "-",
                  },
                  {
                    key: "resolution",
                    label: t("screenshot.resolution"),
                    value:
                      screenshot.width && screenshot.height
                        ? `${screenshot.width} × ${screenshot.height}`
                        : "-",
                  },
                  {
                    key: "size",
                    label: t("screenshot.size"),
                    value: formatSizeKb(screenshot.bytes),
                  },
                  {
                    key: "delivery",
                    label: t("screenshot.delivery"),
                    value: deliveryLabel,
                  },
                  {
                    key: "summary",
                    label: t("screenshot.summary"),
                    value: screenshot.summary || "-",
                  },
                ]}
              />
            </Stack>
          ) : (
            <EmptyState
              title={t("screenshot.emptyTitle")}
              description={t("screenshot.emptyDesc")}
            />
          )}
        </Card>

        <Grid cols={2} gap={16}>
          <Card title={t("stage.cardTitle")}>
            {stage ? (
              <Stack gap={12}>
                <KeyValue
                  items={[
                    { key: "stage", label: t("stage.code"), value: stage.stage || "-" },
                    {
                      key: "updated_at",
                      label: t("stage.updatedAt"),
                      value: stage.updated_at || "-",
                    },
                    { key: "summary", label: t("stage.summary"), value: stage.summary || "-" },
                  ]}
                />
                {stageTips.length > 0 ? (
                  <List items={stageTips} render={(tip) => <Text>{tip}</Text>} />
                ) : null}
              </Stack>
            ) : (
              <EmptyState title={t("stage.emptyTitle")} description={t("stage.emptyDesc")} />
            )}
          </Card>

          <Card title={t("roguelike.cardTitle")}>
            {roguelike ? (
              <Stack gap={12}>
                <KeyValue
                  items={[
                    {
                      key: "theme",
                      label: t("roguelike.theme"),
                      value: roguelike.theme || t("roguelike.themeUnknown"),
                    },
                    {
                      key: "operators",
                      label: t("roguelike.operators"),
                      value: String(roguelike.operators_count ?? 0),
                    },
                    {
                      key: "hope",
                      label: t("roguelike.hope"),
                      value: roguelike.hope === null || roguelike.hope === undefined ? "-" : String(roguelike.hope),
                    },
                    {
                      key: "layer",
                      label: t("roguelike.layer"),
                      value: roguelike.layer === null || roguelike.layer === undefined ? "-" : String(roguelike.layer),
                    },
                    {
                      key: "updated_at",
                      label: t("roguelike.updatedAt"),
                      value: roguelike.updated_at || "-",
                    },
                  ]}
                />
                {roguelikeTips.length > 0 ? (
                  <List items={roguelikeTips} render={(tip) => <Text>{tip}</Text>} />
                ) : null}
              </Stack>
            ) : (
              <EmptyState
                title={t("roguelike.emptyTitle")}
                description={t("roguelike.emptyDesc")}
              />
            )}
          </Card>
        </Grid>

        <Card title={t("memory.cardTitle")}>
          <Stack gap={12}>
            <KeyValue
              items={[
                {
                  key: "last_stage",
                  label: t("memory.lastStage"),
                  value: memory.last_stage || t("memory.none"),
                },
                {
                  key: "operators_cache",
                  label: t("memory.operatorsCache"),
                  value: memory.operators_ready ? t("memory.ready") : t("memory.notWired"),
                },
                {
                  key: "depot_cache",
                  label: t("memory.depotCache"),
                  value: memory.depot_ready ? t("memory.ready") : t("memory.notWired"),
                },
              ]}
            />
            <Divider />
            <KeyValue
              items={[
                {
                  key: "adb_address",
                  label: t("config.adbAddress"),
                  value: arknightsCfg.adb_address || t("config.adbAddressUnset"),
                },
                {
                  key: "adb_connect_config",
                  label: t("config.connectProfile"),
                  value: arknightsCfg.adb_connect_config || "General",
                },
                {
                  key: "use_env_proxy",
                  label: t("config.useEnvProxy"),
                  value:
                    arknightsCfg.use_env_proxy === false
                      ? t("config.disabled")
                      : t("config.enabled"),
                },
                {
                  key: "max_inline_image_mb",
                  label: t("config.inlineLimit"),
                  value: `${arknightsCfg.max_inline_image_mb ?? 2} MB`,
                },
              ]}
            />
            <Tip>{t("footer.readonlyTip")}</Tip>
          </Stack>
        </Card>
      </Stack>
    </Page>
  )
}
