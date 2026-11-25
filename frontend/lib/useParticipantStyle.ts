"use client";

import { useSyncExternalStore } from "react";
import { getOverallStyle, subscribeOverallStyle } from "@/lib/overallStyle";

export function useClaudeStyle() {
  return useSyncExternalStore(subscribeOverallStyle, getOverallStyle, () => "default") === "claude";
}
