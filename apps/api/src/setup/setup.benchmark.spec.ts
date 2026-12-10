import { toBenchmarkResult } from './setup.service';

/** The result run-all's `benchmark` job reports (#313), with fields the contract leaves out. */
const RUN_ALL = {
  profile: 'cpu-16gb',
  model: 'Qwen3.5-4B-Q4_K_M.gguf',
  source: 'started',
  prompt_tokens: 3987,
  prompt_tok_s: 210.4,
  generation_tok_s: 18.2,
  ttft_s: 19.03,
  output_tokens: 64,
  speed: 'ok',
  verdict: 'keep',
  recommended_profile: 'cpu-16gb',
  thresholds: { slow_ttft_s: 20 },
  state_file: 'C:/Users/example/state.json',
  measured_at: '2026-12-10T12:00:00+00:00',
};

describe('toBenchmarkResult', () => {
  it('keeps the numbers, the verdict and the profiles, and drops the rest', () => {
    expect(toBenchmarkResult(RUN_ALL)).toEqual({
      profile: 'cpu-16gb',
      model: 'Qwen3.5-4B-Q4_K_M.gguf',
      source: 'started',
      prompt_tokens: 3987,
      prompt_tok_s: 210.4,
      generation_tok_s: 18.2,
      ttft_s: 19.03,
      speed: 'ok',
      verdict: 'keep',
      recommended_profile: 'cpu-16gb',
    });
  });

  it.each([
    ['a verdict it does not know', { verdict: 'switch' }],
    ['a recommended profile that is no profile id', { recommended_profile: '../x' }],
    ['a negative speed', { generation_tok_s: -1 }],
    ['a time that is no number', { ttft_s: '3' }],
    ['a source it does not know', { source: 'remote' }],
  ])('drops a result with %s', (_what, change) => {
    expect(toBenchmarkResult({ ...RUN_ALL, ...change })).toBeNull();
  });
});
