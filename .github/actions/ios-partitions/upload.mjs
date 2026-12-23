import { DefaultArtifactClient } from '@actions/artifact';
import { resolve } from 'node:path';

const root = resolve('partitions');
const slots = JSON.parse(process.env.IOS_SLOTS);
const client = new DefaultArtifactClient();

async function upload() {
  while (slots.length) {
    const slot = slots.shift();
    const name = `ios-input-${process.env.PIPELINE_CYCLE}-${slot}`;
    const result = await client.uploadArtifact(name, [resolve(root, slot + '.enc')], root,
      { compressionLevel: 0, retentionDays: 14 });
    if (!result.id) throw new Error('Missing partition upload receipt');
  }
}
await Promise.all(Array.from({length: 4}, upload));
