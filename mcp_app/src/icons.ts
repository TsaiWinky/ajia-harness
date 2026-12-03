import type { SvgDataUrl } from "./types";
// @ts-expect-error esbuild resolves this SVG import at build time.
import logo from "../../assets/logo.svg";

export const logoDataUrl: SvgDataUrl = logo;

const SVG_NS = "http://www.w3.org/2000/svg";

function lineIcon(d: string): SVGSVGElement {
  const svg = document.createElementNS(SVG_NS, "svg");
  svg.setAttribute("viewBox", "0 0 16 16");
  svg.setAttribute("stroke", "currentColor");
  svg.setAttribute("stroke-width", "1.6");
  svg.setAttribute("stroke-linecap", "round");
  svg.setAttribute("stroke-linejoin", "round");
  svg.setAttribute("fill", "none");
  svg.setAttribute("aria-hidden", "true");
  const path = svg.appendChild(document.createElementNS(SVG_NS, "path"));
  path.setAttribute("d", d);
  return svg;
}

const circle = "M14 8a6 6 0 1 1-12 0 6 6 0 1 1 12 0Z";

export const trash = () => lineIcon("M2.5 4.5h11m-7.5 0V2.5h4v2M4 4.5l.65 9h6.7l.65-9M7 7v3.5M9 7v3.5");
export const refresh = () => lineIcon("M13.5 6A5.8 5.8 0 0 0 3 4.8L2 6m0-3v3h3m-2.5 4a5.8 5.8 0 0 0 10.5 1.2l1-1.2m0 3v-3h-3");
export const search = () => lineIcon("M11 6.75a4.25 4.25 0 1 1-8.5 0 4.25 4.25 0 1 1 8.5 0ZM10 10l3.5 3.5");
export const chevronRight = () => lineIcon("m6 3.75 4.25 4.25L6 12.25");
export const checkCircle = () => lineIcon(`${circle}M5.25 8l1.8 1.8 3.7-3.6`);
export const xCircle = () => lineIcon(`${circle}M6 6l4 4m0-4-4 4`);
export const slashCircle = () => lineIcon(`${circle}M3.8 12.2l8.4-8.4`);
export const alertTriangle = () => lineIcon("M7.15 2.9a1 1 0 0 1 1.7 0l5.5 9.5a1 1 0 0 1-.85 1.5h-11a1 1 0 0 1-.85-1.5Zm.85 3.35v2.5m0 2.4v.1");
export const infoCircle = () => lineIcon(`${circle}M8 7.5v3.25m0-6v.1`);
export const clock = () => lineIcon(`${circle}M8 4.75V8l2.25 1.5`);
export const rotateCcw = () => lineIcon("M2.5 3v4h4M2.6 7a5.6 5.6 0 1 1 .9 4.25");
export const play = () => lineIcon("M5 2.75 13 8l-8 5.25Z");
export const close = () => lineIcon("m4 4 8 8m0-8-8 8");

export function parseCommitTitle(raw: string): { type: string; scope: string | null; subject: string } | null {
  const match = /^(feat|fix|polish|refactor|chore|docs|test)(?:\(([^()\r\n]+)\))?!?:[ \t]+(\S[^\r\n]*)$/.exec(raw.trim());
  if (!match) return null;
  const [, type, rawScope, subject] = match;
  const scope = rawScope?.trim() ?? null;
  return scope === "" ? null : { type, scope, subject };
}
