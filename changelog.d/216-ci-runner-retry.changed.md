- CI on `main` and `release/**` now reruns the failed jobs once when the only problem is a job
  that never got a hosted runner, so a runner shortage no longer leaves the branch red. Real
  failures and pull request runs are not retried (#216).
