import type { TaskOut } from "../api/types";

export type Strategy = NonNullable<TaskOut["routing_strategy"]>;

/** What `providers/router.py` does with each one, in the words of someone choosing. */
export const STRATEGIES: Record<Strategy, { label: string; hint: string }> = {
  frontier_always: {
    label: "Always the strongest",
    hint: "The strongest configured model does every task.",
  },
  capability_based: {
    label: "By task",
    hint: "Simple tasks go to the cheaper model. Complex ones, and anything about security, go to the strongest.",
  },
  cheap_first_escalate: {
    label: "Cheap first, then escalate",
    hint: "The cheaper model goes first. If verification fails, a second task goes to the strongest one with the budget that is left.",
  },
};

export const STRATEGY_NAMES = Object.keys(STRATEGIES) as Strategy[];

export function isStrategy(value: string): value is Strategy {
  return value in STRATEGIES;
}
