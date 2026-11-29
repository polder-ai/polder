/**
 * Reserved slot in the migration chain; `up()` and `down()` change nothing.
 *
 * The class and name stay so the chain keeps its order on every database. An
 * older version of this migration added a column to a table that migration
 * 000011 drops, and that migration 000002's `down()` drops as well.
 */

import { MigrationInterface } from 'typeorm';

export class ContentFilterBlocks0000041700000000000 implements MigrationInterface {
  name = 'ContentFilterBlocks0000041700000000000';

  async up(): Promise<void> {
    // Nothing to create: see the header comment.
  }

  async down(): Promise<void> {
    // Nothing to undo: see the header comment.
  }
}
