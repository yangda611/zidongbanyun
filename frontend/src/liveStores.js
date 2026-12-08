/** Lightweight external stores for high-frequency logs, task_progress events, and secUid WS snapshots. */

export function createLogStore(maxLogs = 1501) {
  const cap = Math.max(1, Number(maxLogs) || 1501);
  let entries = [];
  const listeners = new Set();

  function emit() {
    for (const listener of [...listeners]) {
      listener();
    }
  }

  return {
    getSnapshot() {
      return entries;
    },
    subscribe(listener) {
      if (typeof listener !== 'function') return () => {};
      listeners.add(listener);
      return () => {
        listeners.delete(listener);
      };
    },
    init(nextLogs) {
      entries = Array.isArray(nextLogs) ? nextLogs.slice(-cap) : [];
      emit();
    },
    append(entry) {
      if (!entry || typeof entry !== 'object') return;
      entries = entries.length >= cap ? [...entries.slice(-(cap - 1)), entry] : [...entries, entry];
      emit();
    },
    clear() {
      if (entries.length === 0) return;
      entries = [];
      emit();
    },
  };
}

export function createTaskProgressBus() {
  const listeners = new Set();

  return {
    subscribe(listener) {
      if (typeof listener !== 'function') return () => {};
      listeners.add(listener);
      return () => {
        listeners.delete(listener);
      };
    },
    emit(task) {
      if (!task || typeof task !== 'object') return;
      for (const listener of [...listeners]) {
        listener(task);
      }
    },
  };
}

export function bufferSecUidJobSnapshot(bufferMap, incoming, shouldApplyFn, maxSize = 32) {
  if (!(bufferMap instanceof Map) || !incoming || !incoming.job_id) return false;
  const jobId = String(incoming.job_id);
  const existing = bufferMap.get(jobId) || null;
  if (typeof shouldApplyFn === 'function' && !shouldApplyFn(existing, incoming)) {
    return false;
  }
  if (!bufferMap.has(jobId) && bufferMap.size >= maxSize) {
    const oldestKey = bufferMap.keys().next().value;
    if (oldestKey !== undefined) bufferMap.delete(oldestKey);
  }
  bufferMap.set(jobId, incoming);
  return true;
}

export function claimSecUidBufferedSnapshot(bufferMap, createdJob, shouldApplyFn) {
  if (!createdJob || !createdJob.job_id) return createdJob;
  if (!(bufferMap instanceof Map)) return createdJob;
  const jobId = String(createdJob.job_id);
  const buffered = bufferMap.get(jobId);
  bufferMap.delete(jobId);
  if (!buffered) return createdJob;
  if (typeof shouldApplyFn === 'function') {
    return shouldApplyFn(createdJob, buffered) ? buffered : createdJob;
  }
  return buffered;
}

export const logStore = createLogStore(1501);
export const taskProgressBus = createTaskProgressBus();
