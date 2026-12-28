/**
 * How many questions of one user may be at fusion at once, waiting or being answered (#300).
 *
 * Fusion answers in order of arrival and does not know users. Without a bound, one user with many
 * questions fills its queue: the others wait behind all of them, or are refused. The gateway knows
 * the user, so it counts here and refuses the question above the bound itself, as fusion does when
 * its queue is full. No name or key of the user goes to fusion.
 *
 * The bound is `api.services.fusion.maxQuestionsPerUser`, and only with sign-in: without it there
 * is one user, or a user id that the browser chose.
 */

import { FusionBusyError } from './fusion.client';

/** `Retry-After` of a refused question, in seconds: what fusion says before it knows better. */
export const USER_SHARE_RETRY_AFTER_S = 30;

export class UserShare {
  private readonly atFusion = new Map<string, number>();

  /** Without `max` there is no bound. */
  constructor(private readonly max: number | undefined) {}

  /**
   * Counts a question of `userId` until the returned function is called (more than once does
   * nothing). Throws FusionBusyError when the user has `max` questions at fusion already.
   */
  take(userId: string | undefined): () => void {
    if (this.max === undefined || !userId) return () => undefined;
    const count = this.atFusion.get(userId) ?? 0;
    if (count >= this.max) {
      throw new FusionBusyError(
        USER_SHARE_RETRY_AFTER_S,
        `not sent to fusion: ${count} questions of this user are there already`,
      );
    }
    this.atFusion.set(userId, count + 1);
    let held = true;
    return () => {
      if (!held) return;
      held = false;
      const left = (this.atFusion.get(userId) ?? 1) - 1;
      if (left > 0) this.atFusion.set(userId, left);
      else this.atFusion.delete(userId);
    };
  }
}
