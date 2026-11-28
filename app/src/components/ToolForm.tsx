import type { MaterialTarget } from "./Studio";
import { DraftDecision, useDraftDecision } from "./DraftDecision";
import { copyText } from "../native";
import { ProposalPreview } from "./ProposalPreview";
import { Button } from "./Button";
import { CorrectionControls } from "./CorrectionControls";
import { useEffect, useId, useImperativeHandle, useRef, useState, type Ref } from "react";
import Form, { getDefaultRegistry } from "@rjsf/core";
import { DEFAULT_ID_SEPARATOR } from "@rjsf/utils";
import { customizeValidator } from "@rjsf/validator-cfworker";
import type { RJSFSchema, UiSchema, WidgetProps, FieldProps, IconButtonProps, ObjectFieldTemplateProps } from "@rjsf/utils";
import { Crosshair, Shuffle, Plus, Trash2, ArrowUp, ArrowDown, Copy, X } from "lucide-react";
import type { Params, Session, Tool } from "../types";
import { queries, run, useSession, useArtifact, imageUrl } from "../data";
import { ImagePicker } from "./ImagePicker";
import { showError, useUI, type PickRequest } from "../store";
import { BIREFNET_MEMORY_NOTE } from "../constants";
import { advancedToolFields } from "../toolPresentation";
import { useEditorPreview } from "../useEditorPreview";
import { EditorPreviewControls } from "./EditorPreviewControls";
const validator = customizeValidator({
  draft: "7", // normalizeSchema converts Pydantic tuples to draft-7 items for RJSF.
  customFormats: {
    "badshop-image": () => true,
    "badshop-point": () => true,
    "badshop-box": () => true,
    "badshop-segment": () => true,
    "badshop-spot": () => true,
    "badshop-seed": () => true,
    color: () => true,
  },
});
export function normalizeSchema(raw: RJSFSchema): RJSFSchema {
  const schema = structuredClone(raw);
  const walk = (node: RJSFSchema) => {
    if (node.anyOf) {
      const nonNull = node.anyOf.filter((s) => typeof s === "object" && s.type !== "null");
      if (nonNull.length === 1 && typeof nonNull[0] === "object") {
        const { anyOf: _, ...rest } = node;
        Object.assign(node, { ...nonNull[0], ...rest });
        delete node.anyOf;
        if (node.default === null) delete node.default;
      }
    }
    if (node.prefixItems && Array.isArray(node.prefixItems)) {
      node.items = node.prefixItems as RJSFSchema[];
      delete node.prefixItems;
    }
    if (
      ["badshop-point", "badshop-box", "badshop-segment", "badshop-spot"].includes(String(node.format)) &&
      Array.isArray(node.items)
    ) {
      node.items = node.items[0];
    }
    Object.values(node.properties ?? {}).forEach((value) => {
      if (typeof value === "object") walk(value);
    });
    if (Array.isArray(node.items))
      node.items.forEach((value) => {
        if (typeof value === "object") walk(value);
      });
    else if (typeof node.items === "object") walk(node.items);
    for (const branch of node.anyOf ?? []) if (typeof branch === "object") walk(branch);
  };
  walk(schema);
  return schema;
}
function FrameSequenceField() { return null; } // Edited by the visual AnimationEditor.
function schemaUI(schema: RJSFSchema): UiSchema {
  const ui: UiSchema = {};
  if (schema.format === "badshop-image") ui["ui:widget"] = "ImagePicker";
  if (schema.format === "color") ui["ui:widget"] = "ColorPicker";
  if (["badshop-point", "badshop-box", "badshop-segment", "badshop-spot"].includes(String(schema.format)))
    ui["ui:field"] = "Coordinates";
  if (schema.format === "badshop-seed") ui["ui:widget"] = "Seed";
  if (
    (schema.type === "number" || schema.type === "integer") &&
    schema.minimum !== undefined &&
    schema.maximum !== undefined
  )
    ui["ui:widget"] = "range";
  for (const [name, child] of Object.entries(schema.properties ?? {}))
    if (typeof child === "object") ui[name] = schemaUI(child);
  if (typeof schema.items === "object" && !Array.isArray(schema.items)) ui.items = schemaUI(schema.items);
  return ui;
}
let sharedColorCtx: CanvasRenderingContext2D | null | undefined;
function getColorContext(): CanvasRenderingContext2D | null {
  if (sharedColorCtx === undefined) {
    sharedColorCtx = typeof CanvasRenderingContext2D !== "undefined"
      ? document.createElement("canvas").getContext("2d")
      : null;
  }
  return sharedColorCtx;
}
function ColorPicker({ id, value, onChange, disabled }: WidgetProps) {
  const str = String(value ?? "#ffffff");
  let swatch = /^#[\da-f]{6}$/i.test(str) ? str : "#ffffff";
  const ctx = getColorContext();
  if (ctx) {
    ctx.fillStyle = "#ffffff";
    ctx.fillStyle = str;
    const normalized = ctx.fillStyle;
    if (/^#[\da-f]{6}$/i.test(normalized)) swatch = normalized;
    else {
      const channels = normalized.match(/[\d.]+/g)?.slice(0, 3);
      if (channels?.length === 3)
        swatch =
          "#" +
          channels.map((channel) => Math.round(Number(channel)).toString(16).padStart(2, "0")).join("");
    }
  }
  return (
    <div className="color-picker">
      <input
        type="color"
        aria-label="Color swatch"
        value={swatch}
        disabled={disabled}
        onChange={(e) => onChange(e.target.value)}
      />
      <input id={id} value={str} disabled={disabled} onChange={(e) => onChange(e.target.value)} />
    </div>
  );
}
function Seed({ id, value, onChange, disabled }: WidgetProps) {
  const numeric = typeof value === "number" && Number.isFinite(value) ? value : value === undefined || value === null || value === "" ? "" : Number(value);
  return (
    <div className="color-picker">
      <input
        id={id}
        type="number"
        value={numeric === "" || !Number.isFinite(numeric) ? "" : numeric}
        disabled={disabled}
        onChange={(e) => {
          if (e.target.value === "") {
            onChange(undefined);
            return;
          }
          const next = e.target.valueAsNumber;
          if (Number.isFinite(next)) onChange(next);
        }}
      />
      <button
        type="button"
        title="New random seed"
        disabled={disabled}
        onClick={() => onChange(Math.floor(Math.random() * 2147483647))}
      >
        <Shuffle size={15} />
      </button>
    </div>
  );
}
interface ToolFormContext {
  advancedFields?: ReadonlySet<string>;
  coordinateImageId: string | null;
  coordinateImageLabel?: string;
}
function cleanParams(params: Params = {}) {
  return Object.fromEntries(
    Object.entries(params).filter(([, value]) => value !== null && value !== undefined),
  );
}
/** Refresh unchanged fields after replay; retain draft edits and identify real conflicts. */
function mergeParameterDraft(draft: Params, baseline: Params, current: Params) {
  const data: Params = {};
  const conflicts: string[] = [];
  const equal = (a: unknown, b: unknown) => JSON.stringify(a) === JSON.stringify(b);
  for (const key of new Set([...Object.keys(baseline), ...Object.keys(draft), ...Object.keys(current)])) {
    const edited = !equal(draft[key], baseline[key]);
    const changed = !equal(current[key], baseline[key]);
    const value = edited ? draft[key] : current[key];
    if (value !== undefined) data[key] = value;
    if (edited && changed && !equal(draft[key], current[key])) conflicts.push(key);
  }
  return { data, conflicts };
}
function Coordinates(props: FieldProps) {
  const { schema, formData, onChange, disabled, fieldPathId } = props;
  const context = props.registry?.formContext as ToolFormContext | undefined;
  const targetImage = context?.coordinateImageId;
  const ownedPick = useRef<PickRequest | null>(null);
  useEffect(() => () => {
    if (ownedPick.current && useUI.getState().pick === ownedPick.current)
      useUI.getState().set({ pick: null });
  }, [targetImage, fieldPathId.$id]);
  const path = fieldPathId.path;
  const itemIndex = path.map((part) => typeof part === "number").lastIndexOf(true);
  const title =
    schema.title ??
    (itemIndex >= 0
      ? `${String(path[itemIndex - 1]).replaceAll("_", " ")} ${Number(path[itemIndex]) + 1}`
      : "Coordinates");
  const kind =
    schema.format === "badshop-box" ? "box" : schema.format === "badshop-segment" ? "segment" : "point";
  const labels =
    kind === "box" || kind === "segment"
      ? ["X1", "Y1", "X2", "Y2"]
      : schema.format === "badshop-spot"
        ? ["X", "Y", "Radius"]
        : ["X", "Y"];
  const value = (Array.isArray(formData) ? formData : []) as number[];
  const change = (next: number[]) => onChange(next, fieldPathId.path);
  return (
    <div className="coordinate-field">
      <label>{title}</label>
      <div className="coordinate-inputs">
        {labels.map((label, i) => (
          <label key={label}>
            {label}
            <input
              type="number"
              id={`${fieldPathId.$id}${DEFAULT_ID_SEPARATOR}${i}`}
              aria-label={`${title} ${label}`}
              disabled={disabled}
              value={Number.isFinite(value[i]) ? value[i] : ""}
              onChange={(e) => {
                const n = e.target.valueAsNumber;
                if (!Number.isFinite(n)) return;
                const next = labels.map((_, j) => (Number.isFinite(value[j]) ? value[j] : 0));
                next[i] = n;
                change(next);
              }}
            />
          </label>
        ))}
      </div>
      <Button
        type="button"
        disabled={disabled || !targetImage}
        onClick={() => {
          if (!targetImage) return;
          const request: PickRequest = {
            kind,
            artifactId: targetImage,
            label: context?.coordinateImageLabel,
            complete: (next) => change(schema.format === "badshop-spot" ? [...next, value[2] ?? 20] : next),
          };
          ownedPick.current = request;
          useUI.getState().set({ pick: request });
        }}
        label="Pick on image"
        icon={Crosshair}
        iconSize={14}
      />
      {!targetImage && <p className="field-description">Choose an input image to pick coordinates.</p>}
      {!props.required && value.length > 0 && (
        <Button
          type="button"
          onClick={() => onChange(undefined, fieldPathId.path)}
          disabled={disabled}
          label="Clear coordinates"
        />
      )}
      <p className="field-description">{schema.description}</p>
    </div>
  );
}
function ArrayAction({
  kind,
  id,
  onClick,
  disabled,
}: {
  kind: "add" | "remove" | "up" | "down" | "copy" | "clear";
} & IconButtonProps) {
  const Icon = {
    add: Plus,
    remove: Trash2,
    up: ArrowUp,
    down: ArrowDown,
    copy: Copy,
    clear: X,
  }[kind];
  const label = {
    add: "Add item",
    remove: "Remove item",
    up: "Move item up",
    down: "Move item down",
    copy: "Copy item",
    clear: "Clear item",
  }[kind];
  return (
    <button
      type="button"
      id={id}
      className="array-action"
      title={label}
      aria-label={label}
      onClick={onClick}
      disabled={disabled}
    >
      <Icon size={14} />
      {kind === "add" && label}
    </button>
  );
}
const arrayButtons = {
  AddButton: (props: IconButtonProps) => <ArrayAction {...props} kind="add" />,
  RemoveButton: (props: IconButtonProps) => <ArrayAction {...props} kind="remove" />,
  MoveUpButton: (props: IconButtonProps) => <ArrayAction {...props} kind="up" />,
  MoveDownButton: (props: IconButtonProps) => <ArrayAction {...props} kind="down" />,
  CopyButton: (props: IconButtonProps) => <ArrayAction {...props} kind="copy" />,
  ClearButton: (props: IconButtonProps) => <ArrayAction {...props} kind="clear" />,
};
const DefaultObjectField = getDefaultRegistry<Params, RJSFSchema, ToolFormContext>().templates.ObjectFieldTemplate;

function AdvancedObjectField(props: ObjectFieldTemplateProps<Params, RJSFSchema, ToolFormContext>) {
  const { advancedFields } = props.registry.formContext;
  const advanced = props.properties.filter(({ name }) => advancedFields?.has(name));
  if (!advanced.length) return <DefaultObjectField {...props} />;
  const basic = props.properties.filter(({ name }) => !advancedFields?.has(name));
  // Keep the full schema and field tree mounted for validation and submission.
  return <DefaultObjectField {...props} properties={[
    ...basic,
    {
      name: "advanced",
      hidden: false,
      content: (
        <details key="advanced" id={`${props.fieldPathId.$id}-advanced`}>
          <summary>Advanced controls</summary>
          {advanced.map(({ content }) => content)}
        </details>
      ),
    },
  ]} />;
}

export function ToolForm({
  tool,
  initial,
  onSubmit,
  submitLabel = "Run tool",
  disabled = false,
  stepId,
  imageLabels,
  previewEnabled = false,
  draftGuard,
  onBrowse,
}: {
  tool: Tool;
  initial?: Params;
  onSubmit: (params: Params) => Promise<unknown>;
  submitLabel?: string;
  disabled?: boolean;
  stepId?: string;
  imageLabels?: Record<string, string>;
  previewEnabled?: boolean;
  draftGuard?: Ref<() => Promise<boolean>>;
  onBrowse?: (target: MaterialTarget) => void;
}) {
  const [edited, setEdited] = useState(false);
  const [baseRevision, setBaseRevision] = useState<number>();
  const { data: session } = useSession();

  const [previewDelay, setPreviewDelay] = useState(300);
  const [divider, setDivider] = useState(50);
  const [previewBackground, setPreviewBackground] = useState("#888888");
  const [finalPreview, setFinalPreview] = useState(true);
  const formId = `tool-${useId().replaceAll(":", "")}`;
  const form = useRef<Form<Params, RJSFSchema, ToolFormContext>>(null);
  const [formData, setFormData] = useState<Params>(() => cleanParams(initial));
  const baseline = useRef(cleanParams(initial));
  const previewBaseline = useRef(cleanParams(initial));
  const initialSignature = JSON.stringify(cleanParams(initial));
  const baselineSignature = useRef(initialSignature);
  const source = useRef({
    data: cleanParams(initial),
    signature: initialSignature,
  });
  source.current = { data: cleanParams(initial), signature: initialSignature };
  const [conflicts, setConflicts] = useState<string[]>([]);
  const [busy, setBusy] = useState(false);
  const submitting = useRef(false);
  const dirty = edited && JSON.stringify(cleanParams(formData)) !== JSON.stringify(cleanParams(previewBaseline.current));
  const staleDraft = !!draftGuard && dirty && baseRevision !== session?.document_revision;
  const decision = useDraftDecision(!!draftGuard && dirty, busy);
  useImperativeHandle(draftGuard, () => decision.request);
  useEffect(() => {
    if ((draftGuard && dirty) || initialSignature === baselineSignature.current || submitting.current) return;
    previewBaseline.current = source.current.data;
    const merged = mergeParameterDraft(formData, baseline.current, source.current.data);
    setFormData(merged.data);
    setConflicts((previous) => [
      ...new Set([
        ...previous.filter(
          (key) => JSON.stringify(merged.data[key]) !== JSON.stringify(source.current.data[key]),
        ),
        ...merged.conflicts,
      ]),
    ]);
    baseline.current = source.current.data;
    baselineSignature.current = initialSignature;
  }, [initialSignature, busy, draftGuard, dirty]);
  const schema = normalizeSchema(tool.schema);
  const ui = schemaUI(schema);
  for (const [name, label] of Object.entries(imageLabels ?? {}))
    ui[name] = { ...ui[name], "ui:title": label };
  const advancedFields = advancedToolFields(tool.name, schema);
  if (advancedFields.size) ui["ui:ObjectFieldTemplate"] = AdvancedObjectField;
  const selectedElement = useUI(state => state.selectedElement);
  if (tool.name === "paste" && stepId && selectedElement?.stepId === stepId && schema.properties?.piece) {
    ui.piece = { ...ui.piece, "ui:title": "Replace picture" };
  }
  if (tool.name === "animation_edit") {
    ui.frames = { "ui:field": "FrameSequence" };
    ui.speed = { "ui:widget": "updown", "ui:options": { inputType: "number" } };
    ui.loop = { "ui:widget": "updown" };
  }
  const pending = session?.steps.find(step => step.id === stepId && session.pending_approvals.includes(step.id));
  const pendingApproval = !!pending;
  const showPreview = !pendingApproval && !!(previewEnabled || stepId || ["animation_edit", "text"].includes(tool.name));
  const preview = useEditorPreview({
    session,
    target: stepId ? { step_id: stepId } : { tool: tool.name },
    scope: stepId && finalPreview ? "final" : "step",
    params: formData,
    active: showPreview && !disabled && !busy && !staleDraft && !conflicts.length && !session?.turn_running && !session?.batch_running,
    dirty,
    delay: previewDelay,
  });
  const plan = preview.result?.plan;
  const finalScope = plan?.scope === "final";
  const targetIndex = session?.steps.findIndex(step => step.id === stepId) ?? -1;
  const originalId = session?.steps[targetIndex]?.outputs[0];
  const finalId = session?.steps.slice(Math.max(0, targetIndex)).reverse().find(step => step.outputs.length)?.outputs[0];
  const { data: original } = useArtifact((finalScope ? finalId : originalId) ?? null);
  const imageFields = Object.entries(schema.properties ?? {}).filter(
    ([, field]) =>
      typeof field === "object" &&
      (field.format === "badshop-image" ||
        (typeof field.items === "object" &&
          !Array.isArray(field.items) &&
          field.items.format === "badshop-image")),
  );
  const imageField = tool.name === "paste" ? "base" : imageFields[0]?.[0];
  const imageValue = imageField ? formData[imageField] : undefined;
  const reference = Array.isArray(imageValue) ? imageValue[0] : imageValue;
  const artifact = typeof reference === "string" ? session?.artifacts[reference] : undefined;
  const context: ToolFormContext = {
    advancedFields,
    coordinateImageId: artifact?.id ?? null,
    coordinateImageLabel: artifact?.label,
  };
  const formAlive = useRef(true);
  const currentInputs = useRef(formData);
  currentInputs.current = formData;
  useEffect(() => {
    formAlive.current = true;
    return () => { formAlive.current = false; };
  }, []);

  function browseImage(field: "base" | "piece") {
    if (!session || !onBrowse) return;
    const revision = session.document_revision;
    const owner = session.context;
    const generation = useUI.getState().documentGeneration;
    const input = formData[field];
    const roles = JSON.stringify(session.creative?.source_roles ?? {});
    const isCurrent = (expected: number) => {
      const current = queries.getQueryData<Session>(["session.get"]);
      return formAlive.current && useUI.getState().documentGeneration === generation &&
        current?.id === session.id && current.document_revision === expected &&
        current.context?.branch_id === owner?.branch_id && JSON.stringify(current.creative?.source_roles ?? {}) === roles &&
        currentInputs.current[field] === input;
    };
    const purpose = field === "base" ? "background" : "subject";
    onBrowse({
      label: `Choose ${purpose}`,
      actionLabel: `Use as ${purpose}`,
      purpose,
      revision,
      isCurrent,
      assign(id, receipt) {
        const expected = receipt?.result_revision ?? revision;
        if ((receipt && receipt.base_revision !== revision) || !isCurrent(expected))
          throw new Error("The material target changed. The picture was added without replacing this field.");
        setFormData(previous => ({ ...previous, [field]: id }));
        setBaseRevision(expected);
        setPreviewDelay(300);
        setEdited(true);
      },
    });
  }

  function markEdited() {
    if (!edited) setBaseRevision(session?.document_revision);
    setEdited(true);
  }

  function discard() {
    preview.clear();
    setEdited(false);
    setBaseRevision(undefined);
    setFormData(source.current.data);
    previewBaseline.current = source.current.data;
    baseline.current = source.current.data;
    baselineSignature.current = source.current.signature;
    setConflicts([]);
  }

  async function submit(submitted: Params) {
    if (staleDraft || !preview.canApply()) return false;
    if (!preview.currentOwner()) throw new Error("The project changed. Review the current controls before applying.");
    preview.clear();
    setBusy(true);
    submitting.current = true;
    const previousSource = source.current.signature;
    try {
      if (await onSubmit(submitted) === false) return false;
      setEdited(false);
      setBaseRevision(undefined);
      previewBaseline.current = submitted;
      setFormData(source.current.signature !== previousSource ? source.current.data : submitted);
      baseline.current = source.current.data;
      baselineSignature.current = source.current.signature;
      setConflicts([]);
      return true;
    } finally {
      submitting.current = false;
      setBusy(false);
    }
  }

  return (
    <Form
      ref={form}
      idPrefix={formId}
      idSeparator={DEFAULT_ID_SEPARATOR}
      schema={schema}
      uiSchema={ui}
      validator={validator}
      fields={{ Coordinates, FrameSequence: FrameSequenceField }}
      formContext={context}
      widgets={{ ImagePicker, ColorPicker, Seed }}
      templates={{ ButtonTemplates: arrayButtons }}
      formData={formData}
      onChange={(event, fieldId) => {
        const next = event.formData ?? {};
        setFormData(next);
        if (fieldId) {
          setPreviewDelay(300);
          markEdited();
        } else if (!edited) previewBaseline.current = next;
      }}
      onSubmit={event => run(() => submit(event.formData ?? {}))}
      disabled={disabled || busy}
      showErrorList="top"
      noHtml5Validate={advancedFields.size > 0}
      onError={(errors) => {
        const advancedError = errors.find(({ property }) => {
          const field = property?.match(/^\.?([^.\[]+)/)?.[1];
          return field !== undefined && advancedFields.has(field);
        });
        if (advancedError) {
          const disclosure = document.getElementById(`${formId}-advanced`);
          if (disclosure instanceof HTMLDetailsElement) disclosure.open = true;
        }
        const error = advancedError ?? errors[0];
        if (error) form.current?.focusOnError(error);
      }}
      omitExtraData
      liveOmit
      experimental_defaultFormStateBehavior={{
        arrayMinItems: { populate: "requiredOnly" },
      }}
    >
      {onBrowse && imageLabels?.base && <div className="compose-material-actions" role="group" aria-label="Find composition pictures">
        <Button type="button" disabled={disabled || busy || staleDraft} label="Find subject" onClick={() => browseImage("piece")} />
        <Button type="button" disabled={disabled || busy || staleDraft} label="Find background" onClick={() => browseImage("base")} />
      </div>}
      {pending && session && <ProposalPreview step={pending} revision={session.document_revision} params={formData} />}
      <CorrectionControls tool={tool.name} stepId={stepId} value={formData}
        disabled={disabled || busy || conflicts.length > 0}
        change={(next, delay = 300) => { setFormData(next); setPreviewDelay(delay); markEdited(); }} />
      {!!conflicts.length && (
        <div className="parameter-conflict" role="alert">
          <p>
            This step changed during replay. Your edits to {conflicts.join(", ")} are preserved. Choose which
            values to use before applying.
          </p>
          <div>
            <Button
              type="button"
              onClick={() => {
                preview.clear();
                setEdited(false);
                setFormData(source.current.data);
                setConflicts([]);
              }}
              label="Use current parameters"
            />
            <Button type="button" onClick={() => setConflicts([])} label="Keep my edits" />
          </div>
        </div>
      )}
      {staleDraft && <div role="alert" className="parameter-conflict">
        <p>The project changed while you were editing. Your draft values are still here.</p>
        <Button type="button" label="Reload saved controls" onClick={discard} />
        <Button type="button" label="Copy draft values" onClick={() => run(() => copyText(JSON.stringify(formData, null, 2)))} />
      </div>}
      {draftGuard && <DraftDecision decision={decision} discard={discard} busy={busy}
        blocked={disabled || staleDraft || preview.busy} label="Unsaved tool changes"
        apply={async () => {
          if (!form.current?.validateForm()) return false;
          try { return await submit(formData); }
          catch (error) { showError(error); return false; }
        }} />}
      {formData.model === "birefnet-general" && <p className="model-memory-note">{BIREFNET_MEMORY_NOTE}</p>}
      {showPreview && <div>
        {stepId && <label><input type="checkbox" checked={finalPreview} disabled={disabled || busy}
          onChange={event => setFinalPreview(event.target.checked)} />Preview final result, including later steps</label>}
        <EditorPreviewControls preview={preview} />
        {stepId && plan && <p>Changes this step. Checks {plan.later_steps} later {plan.later_steps === 1 ? "step" : "steps"} and reuses unchanged results.</p>}
        {plan?.message && <p>{plan.message}{plan.eligible && finalPreview ? " Previewing this step only." : ""}</p>}
        {preview.result?.image && <p>Draft preview · {finalScope ? "Includes later steps" : "This step only"}</p>}
        <Button type="button" label="Cancel changes" disabled={disabled || busy} onClick={discard} />
        {preview.result?.image && <>
          <label>Preview background <select value={previewBackground} onChange={(event) => setPreviewBackground(event.target.value)}>
            <option value="#888888">Gray</option>
            <option value="#ffffff">White</option>
            <option value="#000000">Black</option>
            <option value="#ff00ff">Magenta</option>
          </select></label>
          {original && tool.name !== "animation_edit" && <label>Before / after divider <input type="range" min={0} max={100} value={divider}
            onChange={(event) => setDivider(Number(event.target.value))} /></label>}
          <div style={{ position: "relative", background: previewBackground }}>
            <img alt="Uncommitted preview 1" src={preview.result.image}
              style={{ width: "100%", display: "block", imageRendering: "pixelated" }} />
            {original && tool.name !== "animation_edit" && <img alt="Before correction" src={imageUrl(original)}
              style={{ position: "absolute", inset: 0, width: "100%", height: "100%", objectFit: "contain",
                imageRendering: "pixelated", clipPath: `inset(0 ${100 - divider}% 0 0)` }} />}
          </div>
        </>}
      </div>}
      <Button
        type="submit"
        className="primary form-run"
        disabled={disabled || busy || preview.busy || staleDraft || conflicts.length > 0}
        label={busy ? "Working…" : submitLabel}
      />
    </Form>
  );
}
