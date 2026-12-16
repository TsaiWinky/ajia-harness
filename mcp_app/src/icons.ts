import type { SvgDataUrl } from "./types";
// @ts-expect-error esbuild resolves this SVG import at build time.
import logo from "../../assets/logo.svg";

export const logoDataUrl: SvgDataUrl = logo;

const SVG_NS = "http://www.w3.org/2000/svg";

export function lineIcon(d: string, size?: string, strokeWidth = "1.6"): SVGSVGElement {
  const svg = document.createElementNS(SVG_NS, "svg");
  svg.setAttribute("viewBox", "0 0 16 16");
  svg.setAttribute("stroke", "currentColor");
  svg.setAttribute("stroke-width", strokeWidth);
  if (size) {
    svg.setAttribute("width", size);
    svg.setAttribute("height", size);
  }
  svg.setAttribute("stroke-linecap", "round");
  svg.setAttribute("stroke-linejoin", "round");
  svg.setAttribute("fill", "none");
  svg.setAttribute("aria-hidden", "true");
  const path = svg.appendChild(document.createElementNS(SVG_NS, "path"));
  path.setAttribute("d", d);
  return svg;
}

const circle = "M14 8a6 6 0 1 1-12 0 6 6 0 1 1 12 0Z";

export const history = () => lineIcon("M2.2 6a6 6 0 1 1 .4 5M2 2.5V6h3.5M8 4.7v3.6l2.4 1.4");
export const folder = () => lineIcon("M1.5 4a1.4 1.4 0 0 1 1.4-1.4h3L7.5 4.4h5.6a1.4 1.4 0 0 1 1.4 1.4v6a1.4 1.4 0 0 1-1.4 1.4H2.9a1.4 1.4 0 0 1-1.4-1.4ZM2 6.8h12");
export const inbox = () => lineIcon("M1.5 9 4 3h8l2.5 6v3.2a1 1 0 0 1-1 1h-11a1 1 0 0 1-1-1ZM2 9h3.5a2.5 2.5 0 0 0 5 0H14");
export const branch = () => lineIcon("M4 5v6M12 5v1a2 2 0 0 1-2 2H6a2 2 0 0 0-2 2M6 3.5a2 2 0 1 1-4 0 2 2 0 0 1 4 0Zm0 9a2 2 0 1 1-4 0 2 2 0 0 1 4 0Zm8-9a2 2 0 1 1-4 0 2 2 0 0 1 4 0Z");
export const trash = () => lineIcon("M2.5 4.5h11m-7.5 0V2.5h4v2M4 4.5l.65 9h6.7l.65-9M7 7v3.5M9 7v3.5");
export const copy = () => lineIcon("M6.5 5.5H12a1.5 1.5 0 0 1 1.5 1.5v5.5A1.5 1.5 0 0 1 12 14H6.5A1.5 1.5 0 0 1 5 12.5V7a1.5 1.5 0 0 1 1.5-1.5ZM2.5 10V3.5A1.5 1.5 0 0 1 4 2h6.5");
export const refresh = () => lineIcon("M13.5 6A5.8 5.8 0 0 0 3 4.8L2 6m0-3v3h3m-2.5 4a5.8 5.8 0 0 0 10.5 1.2l1-1.2m0 3v-3h-3");
export const loader = () => lineIcon("M8 2a6 6 0 1 1-6 6");
export const search = () => lineIcon("M11 6.75a4.25 4.25 0 1 1-8.5 0 4.25 4.25 0 1 1 8.5 0ZM10 10l3.5 3.5");
export const chevronRight = () => lineIcon("m6 3.75 4.25 4.25L6 12.25");
export const chevronLeft = () => lineIcon("M10 3.75 5.75 8 10 12.25");
export const chevronDown = () => lineIcon("m3.75 6 4.25 4.25L12.25 6");
export const fileText = () => lineIcon("M4 2h5l3.5 3.5V13a1 1 0 0 1-1 1H4a1 1 0 0 1-1-1V3a1 1 0 0 1 1-1Zm5 0v3.5h3.5M5.5 8.5h4.5m-4.5 2.5h4.5");
export const code = () => lineIcon("M5 4.5 1.5 8 5 11.5m6-7L14.5 8 11 11.5M9.25 3l-2.5 10");
export const activity = () => lineIcon("M1.5 8h3L6 4l3 8 1.5-4h4");
export const externalLink = () => lineIcon("M9 2.5h4.5V7m0-4.5-6 6M6.5 3.5h-3a1 1 0 0 0-1 1v8a1 1 0 0 0 1 1h8a1 1 0 0 0 1-1v-3");
export const check = () => lineIcon("m3.25 8 3.1 3.1 6.4-6.2");
export const x = () => lineIcon("m4 4 8 8m0-8-8 8");
export const shieldCheck = () => lineIcon("M8 1.75 13 4v3.5c0 3.25-2.25 5.5-5 6.75-2.75-1.25-5-3.5-5-6.75V4l5-2.25ZM5.75 8l1.5 1.5 3-3");
export const checkCircle = () => lineIcon(`${circle}M5.25 8l1.8 1.8 3.7-3.6`);
export const xCircle = () => lineIcon(`${circle}M6 6l4 4m0-4-4 4`);
export const slashCircle = () => lineIcon(`${circle}M3.8 12.2l8.4-8.4`);
export const alertTriangle = () => lineIcon("M7.15 2.9a1 1 0 0 1 1.7 0l5.5 9.5a1 1 0 0 1-.85 1.5h-11a1 1 0 0 1-.85-1.5Zm.85 3.35v2.5m0 2.4v.1");
export const infoCircle = () => lineIcon(`${circle}M8 7.5v3.25m0-6v.1`);
export const clock = () => lineIcon(`${circle}M8 4.75V8l2.25 1.5`);
export const rotateCcw = () => lineIcon("M2.5 3v4h4M2.6 7a5.6 5.6 0 1 1 .9 4.25");
export const play = () => lineIcon("M5 2.75 13 8l-8 5.25Z");
export const close = x;

export function parseCommitTitle(raw: string): { type: string; scope: string | null; subject: string } | null {
  const match = /^(feat|fix|polish|refactor|chore|docs|test|review|research)(?:\(([^()\r\n]+)\))?!?:[ \t]+(\S[^\r\n]*)$/.exec(raw.trim());
  if (!match) return null;
  const [, type, rawScope, subject] = match;
  const scope = rawScope?.trim() ?? null;
  return scope === "" ? null : { type, scope, subject };
}
