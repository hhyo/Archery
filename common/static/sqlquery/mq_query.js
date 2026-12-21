/*
 * MQ 查询（MQTT / RabbitMQ）前端控制器。
 *
 * sqlquery.html 注入页面上的 DOM 操作和请求实现；sql/tests/js/ 下的 Node 测试注入假实现。
 * 页面同时最多一个订阅任务；按钮状态只由 mode() 决定。
 */
(function (root, factory) {
    var api = factory();
    if (typeof module === 'object' && module.exports) {
        module.exports = api;
    } else {
        root.ArcheryMqQuery = api;
    }
})(typeof self !== 'undefined' ? self : this, function () {
    'use strict';

    function splitEditorLines(sql) {
        var lines = [];
        String(sql || '').split(/\r?\n/).forEach(function (line) {
            var s = line.trim();
            if (!s || s.charAt(0) === '#') {
                return;
            }
            lines.push(s);
        });
        return lines;
    }

    // Connection-flag sets mirror sql/engines/mq_cli.py so routing agrees with
    // the backend parser: `mqttx -h 127.0.0.1 -p 1883 sub …` is still a sub.
    var MQTT_CONN_FLAGS = {
        '-h': 1, '--host': 1, '-p': 1, '--port': 1, '-u': 1, '--username': 1,
        '-P': 1, '--password': 1, '--ca': 1, '--cert': 1, '--key': 1,
        '--protocol': 1, '--ws-path': 1
    };
    var MQTT_VALUELESS_FLAGS = {'--insecure': 1, '--ws': 1};
    var RABBITMQ_CONN_FLAGS = {
        '-H': 1, '--host': 1, '-P': 1, '--port': 1, '-u': 1, '--username': 1,
        '-p': 1, '--password': 1, '-V': 1, '--vhost': 1
    };

    // POSIX-ish shell words matching shlex on the backend. An opening quote
    // starts a word even when the value is empty (`-P ""`), otherwise the next
    // token (`sub`) is consumed as the flag value.
    function splitShellWords(line) {
        var words = [];
        var current = '';
        var quote = '';
        var inWord = false;
        var s = String(line || '').trim();
        var i;
        for (i = 0; i < s.length; i++) {
            var ch = s.charAt(i);
            if (quote) {
                if (ch === quote) {
                    quote = '';
                } else if (ch === '\\' && quote === '"' && i + 1 < s.length) {
                    i += 1;
                    current += s.charAt(i);
                } else {
                    current += ch;
                }
                continue;
            }
            if (ch === '\\' && i + 1 < s.length) {
                i += 1;
                current += s.charAt(i);
                inWord = true;
                continue;
            }
            if (ch === '"' || ch === "'") {
                quote = ch;
                inWord = true;
                continue;
            }
            if (ch === ' ' || ch === '\t') {
                if (inWord) {
                    words.push(current);
                    current = '';
                    inWord = false;
                }
                continue;
            }
            current += ch;
            inWord = true;
        }
        if (inWord) {
            words.push(current);
        }
        return words;
    }

    function actionToken(line, dbType) {
        var toks = splitShellWords(line);
        if (toks.length && (toks[0] === 'mqttx' || toks[0] === 'rabbitmqadmin')) {
            toks = toks.slice(1);
        }
        var valued = dbType === 'mqtt' ? MQTT_CONN_FLAGS : RABBITMQ_CONN_FLAGS;
        var valueless = dbType === 'mqtt' ? MQTT_VALUELESS_FLAGS : {};
        var i = 0;
        while (i < toks.length) {
            var tok = toks[i];
            if (valueless[tok]) { i += 1; continue; }
            if (valued[tok]) {
                i += 1;
                if (i < toks.length && toks[i].charAt(0) !== '-') { i += 1; }
                continue;
            }
            if (tok.indexOf('--') === 0 && tok.indexOf('=') > 0) {
                var name = tok.split('=')[0];
                if (valued[name] || valueless[name]) { i += 1; continue; }
            }
            break;
        }
        return (toks[i] || '').toLowerCase();
    }

    // Only MQTT sub runs as an async job; RabbitMQ has no async query.
    function isAsyncLine(line, dbType) {
        return dbType === 'mqtt' && actionToken(line, dbType) === 'sub';
    }

    var POLL_INTERVAL_MS = 1000;
    var THROTTLED_RETRY_MS = 5000;
    var MAX_POLLS_AFTER_STOP = 10;
    var TERMINAL = {done: true, failed: true, cancelled: true};
    var ONE_SUB_MSG = '一次只能运行一个订阅（sub）命令，请分开执行';
    var BUSY_MSG = '当前 MQ 查询仍在运行，请先点击“停止”';
    var LOST_JOB_MSG = '任务不存在或已过期';
    var NO_ACCESS_MSG = '无权访问该查询任务';
    var CREATE_FAILED_MSG = '创建任务失败';
    var STOP_UNCONFIRMED_MSG = '未能确认已停止';

    /*
     * deps:
     *   createJob(target, line, ok(data), fail(msg))
     *   getJob(jobId, since, ok(job), fail(httpStatus))
     *   cancelJob(jobId, keepalive)
     *   runSync(line, target, done())
     *   openJobTab(jobId) -> tabN
     *   ownsTab(jobId, tabN) -> bool
     *   render(tabN, view)
     *   setMode('idle' | 'busy' | 'subscribed' | 'stopping')
     *   alert(msg), setTimeout(fn, ms), clearTimeout(handle)
     */
    function createController(deps) {
        var batch = null;
        var job = null;

        function mode() {
            if (job) {
                return job.stopping ? 'stopping' : 'subscribed';
            }
            return batch ? 'busy' : 'idle';
        }

        function syncMode() {
            deps.setMode(mode());
        }

        function view(j) {
            return {
                status: j.status,
                column_list: j.column_list,
                rows: j.rows,
                error: j.error,
                warning: j.warning,
                audit_error: j.audit_error
            };
        }

        function render(j) {
            if (deps.ownsTab(j.jobId, j.tabN)) {
                deps.render(j.tabN, view(j));
            }
        }

        function endJob(j) {
            if (job !== j) {
                return;
            }
            if (j.timer !== null) {
                deps.clearTimeout(j.timer);
                j.timer = null;
            }
            job = null;
            syncMode();
        }

        function schedulePoll(j, delayMs) {
            if (job !== j || j.inFlight) {
                return;
            }
            if (j.timer !== null) {
                deps.clearTimeout(j.timer);
            }
            j.timer = deps.setTimeout(function () {
                j.timer = null;
                poll(j);
            }, delayMs);
        }

        function poll(j) {
            if (job !== j || j.inFlight) {
                return;
            }
            j.inFlight = true;
            deps.getJob(j.jobId, j.rows.length, function (data) {
                j.inFlight = false;
                onPolled(j, data || {});
            }, function (httpStatus) {
                j.inFlight = false;
                onPollFailed(j, httpStatus);
            });
        }

        function merge(j, data) {
            var before = [j.status, j.error, j.warning, j.audit_error,
                j.column_list.join(',')].join('|');
            var rows = data.rows || [];
            var skip = j.rows.length - (Number(data.row_offset) || 0);
            var added = 0;
            for (var i = Math.max(skip, 0); skip >= 0 && i < rows.length; i++) {
                j.rows.push(rows[i]);
                added += 1;
            }
            j.status = data.status || j.status;
            j.error = data.error || '';
            j.warning = data.warning || '';
            j.audit_error = data.audit_error || '';
            if (data.column_list && data.column_list.length) {
                j.column_list = data.column_list.slice();
            }
            var after = [j.status, j.error, j.warning, j.audit_error,
                j.column_list.join(',')].join('|');
            return added > 0 || before !== after;
        }

        // After Stop the same loop keeps polling for the final status. If the
        // server never confirms a terminal status, keep the last known status
        // and say the stop could not be confirmed. cancelled is reserved for
        // a server response.
        function stopPollExhausted(j) {
            if (!j.stopping) {
                return false;
            }
            j.pollsAfterStop += 1;
            return j.pollsAfterStop >= MAX_POLLS_AFTER_STOP;
        }

        function finishStopUnconfirmed(j) {
            if (!j.warning) {
                j.warning = STOP_UNCONFIRMED_MSG;
            } else if (j.warning.indexOf(STOP_UNCONFIRMED_MSG) === -1) {
                j.warning = j.warning + ' | ' + STOP_UNCONFIRMED_MSG;
            }
            render(j);
            endJob(j);
        }

        function onPolled(j, data) {
            if (job !== j) {
                return;
            }
            if (!deps.ownsTab(j.jobId, j.tabN)) {
                deps.cancelJob(j.jobId, false);
                endJob(j);
                return;
            }
            var changed = merge(j, data);
            var terminal = !!TERMINAL[j.status];
            if (!terminal && stopPollExhausted(j)) {
                finishStopUnconfirmed(j);
                return;
            }
            if (!terminal && j.stopping) {
                // The first cancel request may have failed; it is idempotent.
                deps.cancelJob(j.jobId, false);
            }
            if (changed) {
                render(j);
            }
            if (terminal) {
                endJob(j);
                return;
            }
            schedulePoll(j, POLL_INTERVAL_MS);
        }

        function onPollFailed(j, httpStatus) {
            if (job !== j) {
                return;
            }
            if (httpStatus === 404 || httpStatus === 403) {
                j.status = 'failed';
                j.error = httpStatus === 404 ? LOST_JOB_MSG : NO_ACCESS_MSG;
                render(j);
                endJob(j);
                return;
            }
            if (stopPollExhausted(j)) {
                finishStopUnconfirmed(j);
                return;
            }
            schedulePoll(j, httpStatus === 429 ? THROTTLED_RETRY_MS : POLL_INTERVAL_MS);
        }

        function startJob(b, line) {
            deps.createJob(b.target, line, function (data) {
                if (!data || !data.job_id) {
                    if (batch === b) {
                        deps.alert((data && data.msg) || CREATE_FAILED_MSG);
                        next(b);
                    }
                    return;
                }
                // Stop or page leave happened while the create was in flight.
                // The job is already queued; cancel it without showing it.
                if (batch !== b) {
                    deps.cancelJob(data.job_id, false);
                    return;
                }
                var j = {
                    jobId: data.job_id,
                    tabN: deps.openJobTab(data.job_id),
                    rows: [],
                    status: 'pending',
                    column_list: [],
                    error: '',
                    warning: '',
                    audit_error: '',
                    stopping: false,
                    pollsAfterStop: 0,
                    timer: null,
                    inFlight: false
                };
                job = j;
                render(j);
                syncMode();
                schedulePoll(j, 0);
                next(b);
            }, function (msg) {
                if (batch !== b) {
                    return;
                }
                deps.alert(msg || CREATE_FAILED_MSG);
                next(b);
            });
        }

        function next(b) {
            if (batch !== b) {
                return;
            }
            if (b.index >= b.lines.length) {
                batch = null;
                syncMode();
                return;
            }
            var line = b.lines[b.index];
            b.index += 1;
            if (isAsyncLine(line, b.dbType)) {
                startJob(b, line);
                return;
            }
            deps.runSync(line, b.target, function () {
                next(b);
            });
        }

        function refuseIfActive() {
            if (!batch && !job) {
                return false;
            }
            deps.alert(BUSY_MSG);
            syncMode();
            return true;
        }

        function runBatch(lines, dbType, target) {
            if (refuseIfActive()) {
                return false;
            }
            var subs = lines.filter(function (line) {
                return isAsyncLine(line, dbType);
            }).length;
            if (subs > 1) {
                deps.alert(ONE_SUB_MSG);
                syncMode();
                return false;
            }
            var b = {lines: lines.slice(), index: 0, dbType: dbType, target: target};
            batch = b;
            syncMode();
            next(b);
            return true;
        }

        function stop() {
            batch = null;
            var j = job;
            if (j && !j.stopping) {
                j.stopping = true;
                deps.cancelJob(j.jobId, false);
                schedulePoll(j, 0);
            }
            syncMode();
        }

        function onTabClosed(jobId) {
            if (job && job.jobId === jobId) {
                var j = job;
                deps.cancelJob(j.jobId, false);
                endJob(j);
            }
        }

        function onPageLeave() {
            batch = null;
            if (job) {
                var j = job;
                if (j.timer !== null) {
                    deps.clearTimeout(j.timer);
                    j.timer = null;
                }
                job = null;
                deps.cancelJob(j.jobId, true);
            }
            // A page restored from the back/forward cache must not keep Stop.
            syncMode();
        }

        return {
            runBatch: runBatch,
            refuseIfActive: refuseIfActive,
            stop: stop,
            onTabClosed: onTabClosed,
            onPageLeave: onPageLeave,
            hasJob: function () { return !!job; },
            mode: mode,
            syncMode: syncMode
        };
    }

    return {
        splitEditorLines: splitEditorLines,
        splitShellWords: splitShellWords,
        actionToken: actionToken,
        isAsyncLine: isAsyncLine,
        createController: createController,
        POLL_INTERVAL_MS: POLL_INTERVAL_MS,
        THROTTLED_RETRY_MS: THROTTLED_RETRY_MS,
        MAX_POLLS_AFTER_STOP: MAX_POLLS_AFTER_STOP,
        ONE_SUB_MSG: ONE_SUB_MSG,
        BUSY_MSG: BUSY_MSG,
        LOST_JOB_MSG: LOST_JOB_MSG,
        NO_ACCESS_MSG: NO_ACCESS_MSG,
        STOP_UNCONFIRMED_MSG: STOP_UNCONFIRMED_MSG
    };
});
