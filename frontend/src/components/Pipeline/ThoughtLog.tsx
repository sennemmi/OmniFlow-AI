import { useEffect, useRef, useState } from 'react';
import { Terminal, Cpu, Search, FileCode, AlertTriangle, CheckCircle, Pause, Brain, RefreshCw, Activity, Server, Gauge } from 'lucide-react';

// ============================================
// Agent Terminal - SSE Real-time Log Stream Component
// Professional light theme terminal design
// Enhanced with system metrics and error details
// ============================================

interface LogEntry {
  id: string;
  timestamp: Date;
  type: 'info' | 'thinking' | 'action' | 'warning' | 'success' | 'error' | 'paused' | 'thought' | 'system' | 'metrics';
  message: string;
  details?: string;
  isThought?: boolean;
  source?: string;
  extra?: Record<string, unknown>;
}

interface ThoughtLogProps {
  pipelineId: string;
  stageId?: string;
  status?: string;
  isRunning?: boolean;
}

// SSE log level mapping to UI type
function levelToType(level: string): LogEntry['type'] {
  const map: Record<string, LogEntry['type']> = {
    debug: 'info',
    info: 'info',
    warning: 'warning',
    error: 'error',
    success: 'success',
    thought: 'thought',
    system: 'system',
    metrics: 'metrics',
  };
  return map[level] ?? 'info';
}

// Stage name mapping to display text
function stageToLabel(stage: string): string {
  const map: Record<string, string> = {
    REQUIREMENT: 'Requirement Analysis',
    DESIGN: 'Technical Design',
    CODING: 'Code Generation',
    CODER: 'Code Generation',
    UNIT_TESTING: 'Layered Testing',
    TESTER: 'Layered Testing',
    CODE_REVIEW: 'Code Review',
    DELIVERY: 'Code Delivery',
    SYSTEM: 'System',
    METRICS: 'Metrics',
    ERROR: 'Error',
    STACK_TRACE: 'Stack Trace',
  };
  return map[stage] ?? stage;
}

const typeIcons = {
  info: Terminal,
  thinking: Cpu,
  action: FileCode,
  warning: AlertTriangle,
  success: CheckCircle,
  error: AlertTriangle,
  paused: Pause,
  thought: Brain,
  system: Server,
  metrics: Gauge,
};

const typeColors = {
  info: 'text-slate-600',
  thinking: 'text-blue-600',
  action: 'text-amber-600',
  warning: 'text-amber-600',
  success: 'text-emerald-600',
  error: 'text-red-600',
  paused: 'text-blue-600',
  thought: 'text-purple-600',
  system: 'text-cyan-600',
  metrics: 'text-orange-600',
};

const typeLabels = {
  info: 'INFO',
  thinking: 'THINK',
  action: 'ACTION',
  warning: 'WARN',
  success: 'SUCCESS',
  error: 'ERROR',
  paused: 'PAUSED',
  thought: 'THOUGHT',
  system: 'SYSTEM',
  metrics: 'METRICS',
};

// Source colors
const sourceColors: Record<string, string> = {
  backend: 'border-l-blue-500',
  system: 'border-l-cyan-500',
  frontend: 'border-l-purple-500',
};

// Reconnect configuration
const RECONNECT_CONFIG = {
  initialDelay: 1000,
  maxDelay: 30000,
  maxAttempts: 10,
  backoffMultiplier: 2,
};

interface StreamLog {
  seq?: number;
  level: string;
  msg: string;
  stage: string;
  source?: string;
  is_thought?: boolean;
  [key: string]: unknown;
}

// A new pipeline starts with its own cursor, logs and connection.
export function ThoughtLog(props: ThoughtLogProps) {
  return <PipelineLogStream key={props.pipelineId} {...props} />;
}

function PipelineLogStream({ pipelineId, stageId, status, isRunning: initialIsRunning = true }: ThoughtLogProps) {
  const [logs, setLogs] = useState<LogEntry[]>([]);
  const [connectionStatus, setConnectionStatus] = useState<'connecting' | 'connected' | 'disconnected' | 'reconnecting' | 'complete'>('connecting');
  const [attempt, setAttempt] = useState(0);
  const [replayGap, setReplayGap] = useState(false);
  const [showSystemLogs, setShowSystemLogs] = useState(true);
  const [showMetrics, setShowMetrics] = useState(true);
  const scrollRef = useRef<HTMLDivElement>(null);
  const cursorRef = useRef(0);
  const reconnectRef = useRef<(() => void) | null>(null);
  const terminal = status === 'success' || status === 'failed';
  const isRunning = connectionStatus !== 'complete' && (status ? status === 'running' : initialIsRunning);

  useEffect(() => {
    if (!pipelineId) return;
    let source: EventSource | null = null;
    let timer: ReturnType<typeof setTimeout> | undefined;
    let attempts = 0;

    function close() {
      clearTimeout(timer);
      source?.close();
      source = null;
    }

    function connect() {
      close();
      const query = cursorRef.current ? `?last_event_id=${cursorRef.current}` : '';
      const stream = new EventSource(`${(import.meta.env.VITE_API_BASE_URL || '/api/v1').replace(/\/$/, '')}/pipeline/${encodeURIComponent(pipelineId)}/logs${query}`);
      source = stream;

      stream.onopen = () => {
        if (source === stream) setConnectionStatus('connected');
      };
      stream.onmessage = (event) => {
        if (source !== stream) return;
        try {
          const { seq, level, msg, stage, source: origin, is_thought, ts, ...extra } = JSON.parse(event.data) as StreamLog;
          const id = event.lastEventId ? Number(event.lastEventId) : seq;
          if (typeof id !== 'number' || !Number.isSafeInteger(id) || id <= cursorRef.current ||
              (seq !== undefined && seq !== id) || typeof msg !== 'string') return;

          const timestamp = new Date();
          if (typeof ts === 'string' && /^\d{2}:\d{2}:\d{2}$/.test(ts)) {
            const [hours, minutes, seconds] = ts.split(':').map(Number);
            timestamp.setHours(hours, minutes, seconds, 0);
          }
          cursorRef.current = id;
          attempts = 0;
          setLogs(previous => [...previous, {
            id: String(id), timestamp, type: levelToType(level), message: msg,
            details: stageToLabel(stage), isThought: is_thought, source: origin || 'backend', extra,
          }].slice(-500));
        } catch (error) {
          console.error('Failed to parse SSE message:', error);
        }
      };
      stream.addEventListener('replay-gap', () => {
        if (source === stream) setReplayGap(true);
      });
      stream.addEventListener('done', () => {
        if (source !== stream) return;
        close();
        setConnectionStatus('complete');
      });
      stream.onerror = () => {
        if (source !== stream) return;
        close();
        if (attempts >= RECONNECT_CONFIG.maxAttempts) {
          setConnectionStatus('disconnected');
          return;
        }
        attempts += 1;
        setAttempt(attempts);
        setConnectionStatus('reconnecting');
        const delay = Math.min(
          RECONNECT_CONFIG.initialDelay * RECONNECT_CONFIG.backoffMultiplier ** (attempts - 1),
          RECONNECT_CONFIG.maxDelay,
        );
        timer = setTimeout(connect, delay);
      };
    }

    reconnectRef.current = () => {
      attempts = 0;
      connect();
    };
    // Terminal pipelines can still replay their retained logs.
    timer = setTimeout(connect, 0);
    return () => {
      close();
      reconnectRef.current = null;
    };
  }, [pipelineId, terminal]);

  const handleManualReconnect = () => {
    setConnectionStatus('connecting');
    reconnectRef.current?.();
  };

  // Auto scroll to bottom
  useEffect(() => {
    if (scrollRef.current) {
      scrollRef.current.scrollTop = scrollRef.current.scrollHeight;
    }
  }, [logs]);

  // Get connection status display
  const getConnectionStatus = () => {
    switch (connectionStatus) {
      case 'connected':
        return { text: 'LIVE', color: 'text-emerald-600', bg: 'bg-emerald-500', animate: true };
      case 'connecting':
        return { text: 'CONNECTING', color: 'text-amber-600', bg: 'bg-amber-500', animate: true };
      case 'reconnecting':
        return { text: `RECONNECTING ${attempt}/${RECONNECT_CONFIG.maxAttempts}`, color: 'text-amber-600', bg: 'bg-amber-500', animate: true };
      case 'complete':
        return { text: 'COMPLETE', color: 'text-slate-500', bg: 'bg-slate-400', animate: false };
      default:
        return { text: 'OFFLINE', color: 'text-slate-400', bg: 'bg-slate-400', animate: false };
    }
  };

  const connStatus = getConnectionStatus();

  // Filter logs based on settings
  const filteredLogs = logs.filter(log => {
    if (log.type === 'system' && !showSystemLogs) return false;
    if (log.type === 'metrics' && !showMetrics) return false;
    return true;
  });

  // Format extra data for display
  const formatExtra = (extra?: Record<string, unknown>): string => {
    if (!extra) return '';
    const entries = Object.entries(extra).slice(0, 3);
    return entries.map(([k, v]) => `${k}=${v}`).join(' | ');
  };

  return (
    <div className="h-[600px] flex flex-col bg-white rounded-lg border border-slate-200 overflow-hidden shadow-sm">
      {replayGap && <p role="status" className="px-4 py-2 text-xs text-amber-800">部分早期日志已超出服务器的重放保留范围。</p>}
      {status === 'paused' && <p className="px-4 py-2 text-xs text-blue-700">流水线已暂停，等待处理。</p>}
      {/* Terminal Header */}
      <div className="flex items-center justify-between px-4 py-2.5 bg-slate-50 border-b border-slate-200 flex-shrink-0">
        <div className="flex items-center gap-3">
          <div className="flex items-center gap-2">
            <Terminal className="w-4 h-4 text-slate-500" />
            <span className="text-sm font-medium text-slate-800">Agent Terminal</span>
          </div>
          <div className="h-4 w-px bg-slate-300" />
          <div className="flex items-center gap-2">
            <span className={`w-2 h-2 rounded-full ${connStatus.bg} ${connStatus.animate ? 'animate-pulse' : ''}`} />
            <span className={`text-xs font-mono ${connStatus.color}`}>{connStatus.text}</span>
          </div>
        </div>
        <div className="flex items-center gap-3">
          {/* Filter toggles */}
          <div className="flex items-center gap-2 mr-2">
            <button
              onClick={() => setShowSystemLogs(!showSystemLogs)}
              className={`flex items-center gap-1 px-2 py-1 text-xs rounded transition-colors ${
                showSystemLogs ? 'bg-cyan-100 text-cyan-700' : 'text-slate-400 hover:text-slate-600'
              }`}
            >
              <Server className="w-3 h-3" />
              <span className="font-mono">SYSTEM</span>
            </button>
            <button
              onClick={() => setShowMetrics(!showMetrics)}
              className={`flex items-center gap-1 px-2 py-1 text-xs rounded transition-colors ${
                showMetrics ? 'bg-orange-100 text-orange-700' : 'text-slate-400 hover:text-slate-600'
              }`}
            >
              <Gauge className="w-3 h-3" />
              <span className="font-mono">METRICS</span>
            </button>
          </div>
          {(connectionStatus === 'disconnected' || connectionStatus === 'reconnecting') && (
            <button
              onClick={handleManualReconnect}
              className="flex items-center gap-1.5 px-2.5 py-1 text-xs text-slate-500 hover:text-slate-700 hover:bg-slate-100 rounded transition-colors"
              title="Reconnect log stream"
            >
              <RefreshCw className="w-3 h-3" />
              <span className="font-mono">RECONNECT</span>
            </button>
          )}
          <div className="flex items-center gap-1.5">
            <div className="w-3 h-3 rounded-full bg-red-400" />
            <div className="w-3 h-3 rounded-full bg-amber-400" />
            <div className="w-3 h-3 rounded-full bg-emerald-400" />
          </div>
        </div>
      </div>

      {/* Terminal Content */}
      <div
        ref={scrollRef}
        className="flex-1 overflow-y-auto p-0 font-mono text-sm bg-white min-h-0 scrollbar-hide"
      >
        {filteredLogs.length === 0 ? (
          <div className="flex flex-col items-center justify-center h-full text-slate-400">
            <Activity className="w-8 h-8 mb-3 opacity-50" />
            <p className="text-sm font-mono">
              {connectionStatus === 'connecting' ? 'Connecting to log stream...' :
               connectionStatus === 'reconnecting' ? `Reconnecting (${attempt}/${RECONNECT_CONFIG.maxAttempts})...` :
               connectionStatus === 'complete' ? 'Log stream complete.' :
               connectionStatus === 'disconnected' ? 'Log stream offline.' : 'Waiting for Agent to start...'}
            </p>
          </div>
        ) : (
          <div className="divide-y divide-slate-100">
            {filteredLogs.map((log, index) => {
              const Icon = typeIcons[log.type];
              const isLast = index === filteredLogs.length - 1;
              const timeStr = log.timestamp.toLocaleTimeString('zh-CN', {
                hour: '2-digit',
                minute: '2-digit',
                second: '2-digit',
              });
              const sourceBorder = sourceColors[log.source || 'backend'] || 'border-l-slate-300';

              return (
                <div
                  key={log.id}
                  className={`flex items-start gap-3 px-4 py-2 hover:bg-slate-50 transition-colors border-l-2 ${sourceBorder} ${
                    isLast ? 'bg-blue-50/50' : ''
                  } ${log.type === 'error' ? 'bg-red-50/50' : ''}`}
                >
                  <span className="text-xs text-slate-400 flex-shrink-0 font-mono mt-0.5 w-16">
                    {timeStr}
                  </span>
                  <div className="flex items-center gap-2 flex-shrink-0 w-24">
                    <Icon className={`w-3.5 h-3.5 ${typeColors[log.type]}`} />
                    <span className={`text-xs font-mono font-semibold ${typeColors[log.type]}`}>
                      {typeLabels[log.type]}
                    </span>
                  </div>
                  <div className="flex-1 min-w-0">
                    <span className={`text-sm ${typeColors[log.type]} ${log.type === 'error' ? 'font-semibold' : ''}`}>
                      {log.message}
                      {isLast && isRunning && log.type !== 'paused' && (
                        <span className="inline-block w-2 h-4 ml-1 bg-blue-500 animate-pulse" />
                      )}
                    </span>
                    {log.details && (
                      <span className="text-xs text-slate-400 ml-2">
                        [{log.details}]
                      </span>
                    )}
                    {log.extra && Object.keys(log.extra).length > 0 && (
                      <span className="text-xs text-slate-400 ml-2">
                        ({formatExtra(log.extra)})
                      </span>
                    )}
                  </div>
                </div>
              );
            })}
          </div>
        )}
      </div>

      {/* Terminal Footer */}
      <div className="flex items-center justify-between px-4 py-2 bg-slate-50 border-t border-slate-200 text-xs flex-shrink-0">
        <div className="flex items-center gap-6">
          <span className="text-slate-500 font-mono">
            LOGS: <span className="text-slate-700">{logs.length}</span>
            {logs.length !== filteredLogs.length && (
              <span className="text-slate-400"> ({filteredLogs.length} shown)</span>
            )}
          </span>
          <span className="text-slate-500 font-mono">
            STAGE: <span className="text-blue-600">{stageId ? stageToLabel(stageId).toUpperCase() : 'INIT'}</span>
          </span>
          <span className="text-slate-500 font-mono">
            STATUS: <span className={isRunning ? 'text-emerald-600' : 'text-slate-500'}>{isRunning ? 'RUNNING' : 'IDLE'}</span>
          </span>
        </div>
        <div className="flex items-center gap-1.5 text-slate-400">
          <Search className="w-3 h-3" />
          <span className="font-mono">LIVE STREAM</span>
        </div>
      </div>
    </div>
  );
}
