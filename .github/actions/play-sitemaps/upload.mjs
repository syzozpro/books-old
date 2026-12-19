import { DefaultArtifactClient } from '@actions/artifact';
import { readFile } from 'node:fs/promises';
import { resolve } from 'node:path';
import { createHash } from 'node:crypto';

const plan = JSON.parse(await readFile('pipeline-plan.json', 'utf8'));
const hashes = plan.prepared_play.sha256;
if (plan.provider !== 'google_play' || hashes.length !== plan.workers ||
    plan.github.run_id !== process.env.GITHUB_RUN_ID ||
    plan.github.attempt !== Number(process.env.GITHUB_RUN_ATTEMPT)) {
  throw new Error('Wrong Play plan for this run');
}
const dir = resolve('prepared-play');
const client = new DefaultArtifactClient();
let next = 0;
async function upload() {
  while (next < hashes.length) {
    const slot = next++;
    const file = resolve(dir, slot + '.enc');
    const hash = createHash('sha256').update(await readFile(file)).digest('hex');
    if (hash !== hashes[slot]) throw new Error('Partition checksum mismatch');
    const name = ['play-sitemaps', plan.cycle, plan.github.attempt, slot].join('-');
    const result = await client.uploadArtifact(name, [file], dir, {
      compressionLevel: 0, retentionDays: 14
    });
    if (!result.id) throw new Error('Upload receipt missing for ' + name);
  }
}
await Promise.all(Array.from({length: 4}, upload));
