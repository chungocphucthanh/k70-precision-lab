(function (globalScope) {
  'use strict';

  var MODULE_ID = 'k70p_runtime';
  var VALID_MODES = ['auto', 'tec_cooler', 'cool', 'stock'];
  var PKG_REGEX = /^[A-Za-z0-9_]+(\.[A-Za-z0-9_]+)+$/;
  var pollTimer = null;

  function ksuExec(cmd, opts, timeoutMs) {
    if (opts === undefined) opts = {};
    if (timeoutMs === undefined) timeoutMs = 8000;

    return new Promise(function (resolve, reject) {
      var ksuBridge = globalScope && globalScope.ksu;
      if (!ksuBridge || typeof ksuBridge.exec !== 'function') {
        reject(new Error('KSU/APatch WebUI bridge unavailable'));
        return;
      }

      var cbName = '__k70p_cb_' + Date.now() + '_' + Math.random().toString(36).slice(2, 8);
      var settled = false;

      var timer = setTimeout(function () {
        if (settled) return;
        settled = true;
        delete globalScope[cbName];
        reject(new Error('ksu.exec timeout after ' + timeoutMs + 'ms'));
      }, timeoutMs);

      globalScope[cbName] = function (errno, stdout, stderr) {
        if (settled) return;
        settled = true;
        clearTimeout(timer);
        delete globalScope[cbName];
        if (Number(errno) === 0) {
          resolve({
            errno: 0,
            stdout: String(stdout || ''),
            stderr: String(stderr || '')
          });
        } else {
          reject(new Error(String(stderr || ('Command failed with errno ' + errno))));
        }
      };

      try {
        ksuBridge.exec(cmd, JSON.stringify(opts), cbName);
      } catch (err) {
        if (!settled) {
          settled = true;
          clearTimeout(timer);
          delete globalScope[cbName];
          reject(err);
        }
      }
    });
  }

  function buildModuleCmd(scriptRelPath, args) {
    var suffix = args ? (' ' + args) : '';
    return [
      'for d in /data/adb/modules/' + MODULE_ID + ' /data/adb/ap/modules/' + MODULE_ID,
      'do',
      '  if [ -d "$d" ]; then',
      '    sh "$d/' + scriptRelPath + '"' + suffix,
      '    exit 0',
      '  fi',
      'done',
      'exit 1'
    ].join('\n');
  }

  function buildReadDataCmd(relPath) {
    return [
      'for d in /data/adb/modules/' + MODULE_ID + ' /data/adb/ap/modules/' + MODULE_ID,
      'do',
      '  if [ -f "$d/' + relPath + '" ]; then',
      '    cat "$d/' + relPath + '"',
      '    exit 0',
      '  fi',
      'done',
      'exit 1'
    ].join('\n');
  }

  function validateMode(mode) {
    return VALID_MODES.indexOf(mode) !== -1;
  }

  function validatePackageName(pkg) {
    return typeof pkg === 'string' && PKG_REGEX.test(pkg);
  }

  function setMode(mode) {
    if (!validateMode(mode)) {
      return Promise.reject(new Error('Invalid mode: ' + mode));
    }
    return ksuExec(buildModuleCmd('action.sh', 'set-mode ' + mode));
  }

  function resetStock() {
    return ksuExec(buildModuleCmd('action.sh', 'reset-stock'));
  }

  function addGame(pkg) {
    var trimmed = String(pkg || '').trim();
    if (!validatePackageName(trimmed)) {
      return Promise.reject(new Error('Invalid package name: ' + trimmed));
    }
    return ksuExec(buildModuleCmd('action.sh', 'add-game ' + trimmed));
  }

  function removeGame(pkg) {
    var trimmed = String(pkg || '').trim();
    if (!validatePackageName(trimmed)) {
      return Promise.reject(new Error('Invalid package name: ' + trimmed));
    }
    return ksuExec(buildModuleCmd('action.sh', 'remove-game ' + trimmed));
  }

  function fetchRuntimeState() {
    return ksuExec(buildReadDataCmd('data/runtime_state.json')).then(function (res) {
      return JSON.parse(res.stdout);
    });
  }

  function fetchProfiles() {
    return ksuExec(buildReadDataCmd('data/profiles.json')).then(function (res) {
      return JSON.parse(res.stdout);
    });
  }

  function formatTemp(val) {
    if (val === null || val === undefined || isNaN(Number(val))) {
      return '-- °C';
    }
    return Number(val).toFixed(1) + ' °C';
  }

  function setToast(msg, isError) {
    if (typeof document === 'undefined') return;
    var el = document.getElementById('toast-bar');
    if (!el) return;
    el.textContent = msg;
    el.className = isError ? 'toast-bar error' : 'toast-bar';
  }

  function renderState(state) {
    if (typeof document === 'undefined' || !state) return;

    var modeBadge = document.getElementById('active-mode-badge');
    if (modeBadge) modeBadge.textContent = state.active_mode || 'auto';

    var buttons = document.querySelectorAll('.mode-btn');
    for (var i = 0; i < buttons.length; i++) {
      var btn = buttons[i];
      var isActive = btn.getAttribute('data-mode') === state.active_mode;
      if (isActive) btn.classList.add('active');
      else btn.classList.remove('active');
    }

    var pillDot = document.getElementById('daemon-dot');
    var pillText = document.getElementById('daemon-status-text');
    var pidAlive = state.daemon_pid && Number(state.daemon_pid) > 0;
    if (pillDot) pillDot.className = pidAlive ? 'dot online' : 'dot';
    if (pillText) {
      if (!pidAlive) pillText.textContent = 'Daemon Idle';
      else if (state.screen_on === false) pillText.textContent = 'Screen Off';
      else pillText.textContent = 'Running';
    }

    var ctxBadge = document.getElementById('context-badge');
    if (ctxBadge) {
      ctxBadge.textContent = state.is_game ? 'GAME' : 'DAILY';
      ctxBadge.className = state.is_game ? 'badge game' : 'badge';
    }

    var fgEl = document.getElementById('tel-fg-pkg');
    if (fgEl) fgEl.textContent = state.foreground_pkg || 'none';

    var stageEl = document.getElementById('tel-stage');
    if (stageEl) stageEl.textContent = state.active_stage || '--';

    var tbEl = document.getElementById('tel-tbatt');
    if (tbEl) tbEl.textContent = formatTemp(state.t_batt_c);

    var tsEl = document.getElementById('tel-tskin');
    if (tsEl) tsEl.textContent = formatTemp(state.t_skin_c);

    var tsocEl = document.getElementById('tel-tsoc');
    if (tsocEl) tsocEl.textContent = formatTemp(state.t_soc_c);

    var pidEl = document.getElementById('tel-pid');
    if (pidEl) pidEl.textContent = state.daemon_pid ? String(state.daemon_pid) : '--';

    var errEl = document.getElementById('tel-error');
    if (errEl) {
      if (state.last_error) {
        errEl.textContent = state.last_error;
        errEl.classList.remove('hidden');
      } else {
        errEl.textContent = '';
        errEl.classList.add('hidden');
      }
    }
  }

  function renderGames(packages) {
    if (typeof document === 'undefined') return;
    var listEl = document.getElementById('game-packages-list');
    var countEl = document.getElementById('game-count-badge');
    var items = Array.isArray(packages) ? packages : [];

    if (countEl) countEl.textContent = String(items.length);
    if (!listEl) return;

    listEl.innerHTML = '';
    if (items.length === 0) {
      var emptyLi = document.createElement('li');
      emptyLi.className = 'game-empty';
      emptyLi.textContent = 'No game packages configured';
      listEl.appendChild(emptyLi);
      return;
    }

    for (var i = 0; i < items.length; i++) {
      (function (pkg) {
        var li = document.createElement('li');
        li.className = 'game-item';

        var span = document.createElement('span');
        span.className = 'mono';
        span.textContent = pkg;

        var rmBtn = document.createElement('button');
        rmBtn.type = 'button';
        rmBtn.className = 'btn-remove';
        rmBtn.textContent = 'Remove';
        rmBtn.addEventListener('click', function () {
          removeGame(pkg)
            .then(function () {
              setToast('Removed ' + pkg, false);
              return refreshProfiles();
            })
            .catch(function (err) {
              setToast(err.message, true);
            });
        });

        li.appendChild(span);
        li.appendChild(rmBtn);
        listEl.appendChild(li);
      })(items[i]);
    }
  }

  function refreshState() {
    return fetchRuntimeState()
      .then(function (state) {
        renderState(state);
        return state;
      })
      .catch(function (err) {
        setToast(err.message, true);
      });
  }

  function refreshProfiles() {
    return fetchProfiles()
      .then(function (profiles) {
        renderGames(profiles && profiles.game_packages);
        if (profiles && profiles.active_mode) {
          var badge = document.getElementById('active-mode-badge');
          if (badge && badge.textContent === 'auto' && profiles.active_mode !== 'auto') {
            badge.textContent = profiles.active_mode;
          }
        }
        return profiles;
      })
      .catch(function (err) {
        setToast(err.message, true);
      });
  }

  function initApp() {
    if (typeof document === 'undefined') return;

    var modeButtons = document.querySelectorAll('.mode-btn');
    for (var i = 0; i < modeButtons.length; i++) {
      (function (btn) {
        btn.addEventListener('click', function () {
          var mode = btn.getAttribute('data-mode');
          setMode(mode)
            .then(function () {
              setToast('Mode set to ' + mode, false);
              return refreshState();
            })
            .catch(function (err) {
              setToast(err.message, true);
            });
        });
      })(modeButtons[i]);
    }

    var resetBtn = document.getElementById('btn-emergency-reset');
    if (resetBtn) {
      resetBtn.addEventListener('click', function () {
        resetStock()
          .then(function () {
            setToast('Emergency stock baseline restored', false);
            return refreshState();
          })
          .catch(function (err) {
            setToast(err.message, true);
          });
      });
    }

    var gameForm = document.getElementById('add-game-form');
    var gameInput = document.getElementById('input-game-pkg');
    if (gameForm && gameInput) {
      gameForm.addEventListener('submit', function (ev) {
        ev.preventDefault();
        var pkg = gameInput.value.trim();
        addGame(pkg)
          .then(function () {
            gameInput.value = '';
            setToast('Added ' + pkg, false);
            return refreshProfiles();
          })
          .catch(function (err) {
            setToast(err.message, true);
          });
      });
    }

    refreshProfiles();
    refreshState();
    if (pollTimer) clearInterval(pollTimer);
    pollTimer = setInterval(refreshState, 2000);
  }

  if (typeof document !== 'undefined' && typeof document.addEventListener === 'function') {
    document.addEventListener('DOMContentLoaded', initApp);
  }

  var exported = {
    MODULE_ID: MODULE_ID,
    VALID_MODES: VALID_MODES,
    ksuExec: ksuExec,
    buildModuleCmd: buildModuleCmd,
    buildReadDataCmd: buildReadDataCmd,
    validateMode: validateMode,
    validatePackageName: validatePackageName,
    setMode: setMode,
    resetStock: resetStock,
    addGame: addGame,
    removeGame: removeGame,
    fetchRuntimeState: fetchRuntimeState,
    fetchProfiles: fetchProfiles,
    renderState: renderState,
    renderGames: renderGames,
    initApp: initApp
  };

  if (typeof module !== 'undefined' && module.exports) {
    module.exports = exported;
  } else if (globalScope) {
    globalScope.K70PRuntimeUI = exported;
  }
})(typeof window !== 'undefined' ? window : globalThis);
