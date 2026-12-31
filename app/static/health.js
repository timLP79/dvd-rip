'use strict';

// Shared by the live queue and the persisted library. Source warnings survive
// a successful decode, which cannot recover frames skipped during a read.
function ripReport(health, status, verifying) {
  const live = status === 'running';
  const check = health?.check;
  const paused = live && !verifying && (health?.idle_seconds >= 60 || health?.write_age_seconds >= 60);
  const details = [];
  if (health) {
    if (live && health.output_bytes != null) {
      details.push(`${(health.output_bytes / 1048576).toFixed(1)} MiB written`);
    }
    if (live && !verifying) {
      if (health.write_age_seconds != null) {
        details.push(health.write_age_seconds ? `Size unchanged for ${fmtDuration(health.write_age_seconds)}` : 'File size changed');
      } else {
        details.push(health.idle_seconds ? `No change for ${fmtDuration(health.idle_seconds)}` : 'Waiting for output');
      }
    }
    if (health.longest_pause && !paused) {
      details.push(`Longest pause ${fmtDuration(health.longest_pause)}`);
    }
    const errors = health.drive_errors;
    details.push(errors == null ? 'Drive counter unavailable' :
      `${errors} drive I/O error${errors === 1 ? '' : 's'}`);
  }
  if (check) {
    details.push(check.detail);
    if (check.duration_seconds) details.push(`Runtime ${fmtDuration(Math.round(check.duration_seconds))}`);
    if (check.expected_seconds) details.push(`Scan ${fmtDuration(check.expected_seconds)}`);
    if (check.audio_tracks != null) details.push(`${check.audio_tracks} audio track${check.audio_tracks === 1 ? '' : 's'}`);
  }

  let kind = 'unchecked';
  let label = 'Not checked';
  if (paused) {
    kind = 'review';
    label = 'Possible stall';
  } else if (check?.status === 'failed') {
    kind = 'review';
    label = 'File check failed';
  } else if (health?.drive_errors || check?.status === 'warning') {
    kind = 'review';
    label = 'Review';
  } else if (check?.status === 'passed') {
    kind = 'passed';
    label = 'Decode passed';
  } else if (live) {
    kind = 'live';
    label = verifying ? 'Verifying' : 'Monitoring';
  }
  return {kind, label, text: details.join(' · '), paused};
}
