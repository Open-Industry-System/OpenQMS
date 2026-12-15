import { waitFor } from '@testing-library/react';
import { expect } from 'vitest';

type Action = () => void | Promise<void>;

interface Handoff<Snapshot> {
  /** Read persisted state from the boundary under test, not from preview text. */
  snapshot: () => Snapshot | Promise<Snapshot>;
  start: Action;
  review: Action;
  decide: Action;
  decisionVisible: Action;
  afterDecision: Snapshot;
  next?: { act: Action; persisted: Snapshot };
}

/** Also works for a cancelled or rejected decision: pass the original snapshot as afterDecision. */
export async function expectAssistantHandoff<Snapshot>({
  snapshot, start, review, decide, decisionVisible, afterDecision, next,
}: Handoff<Snapshot>) {
  const before = await snapshot();
  await start();
  await review();
  expect(await snapshot(), 'opening and reviewing may not change the business record or advance its stage').toEqual(before);
  await decide();
  await decisionVisible();
  await waitFor(async () => expect(await snapshot(), 'confirmation must have its stated effect only').toEqual(afterDecision));
  if (next) {
    await next.act();
    await waitFor(async () => expect(await snapshot(), 'only the explicit business action advances the stage').toEqual(next.persisted));
  }
}
