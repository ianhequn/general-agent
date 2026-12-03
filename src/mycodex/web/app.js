    const $ = (id) => document.getElementById(id);
    const timeline = $('timeline');
    let currentRun = null;
    let currentStream = null;
    let followTimeline = true;
    let imagePullActive = false;
    let providerSettingsLoaded = false;
    let networkEditedBeforeProviderLoad = false;
    const editedSettingsBeforeProviderLoad = new Set();
    const approvalCards = new Map();
    const planStepLists = new Map();
    const toolOutputCards = new Map();
    const streamedAssistantCards = new Map();
    const scrollBehavior = () => matchMedia('(prefers-reduced-motion: reduce)').matches ? 'auto' : 'smooth';
    const preferenceKey = 'mycodex.preferences.v1';
    const preferenceIds = ['workspace', 'provider', 'model', 'maxCalls', 'commandTimeout', 'baseUrl', 'apiKeyEnv', 'sandboxImage'];
    const formatUsage = (usage) => usage?.reported_requests
      ? `${usage.input_tokens} / ${usage.output_tokens}`
      : '未提供';
    const runStatusLabels = {
      idle: '未开始', starting: '启动中', running: '运行中', waiting_approval: '等待审批',
      project_done: '已完成', interrupted: '已中断', cancelled: '已取消', cancelling: '正在取消',
      call_limit: '达到请求上限', api_error: '模型请求失败', context_limit: '上下文超限',
      internal_error: '运行错误', error: '启动失败', deleted: '已删除'
    };
    const activeRunStatuses = new Set(['starting', 'running', 'waiting_approval', 'cancelling']);

    function setRunStatus(status) {
      const label = runStatusLabels[status] || status || '未知状态';
      $('stateBadge').dataset.status = status || 'unknown';
      $('stateBadge').textContent = label;
      $('healthText').textContent = label;
    }

    function isNearPageEnd() {
      return window.innerHeight + window.scrollY >= document.documentElement.scrollHeight - 160;
    }

    function appendFileApproval(container, operation) {
      let request;
      try { request = JSON.parse(operation); } catch { return false; }
      const args = request?.arguments;
      if (typeof args?.path !== 'string') return false;
      let edits;
      let title;
      if (request.tool === 'write_file') {
        if (typeof args.content !== 'string') return false;
        title = '新建文件';
        edits = [{new_text: args.content, heading: '文件内容'}];
      } else if (request.tool === 'replace_in_file') {
        if (typeof args.old_text !== 'string' || typeof args.new_text !== 'string') return false;
        title = '修改文件';
        edits = [{old_text: args.old_text, new_text: args.new_text}];
      } else if (request.tool === 'apply_patch') {
        if (!Array.isArray(args.edits) || args.edits.some((edit) => !edit || typeof edit !== 'object'
          || typeof edit.old_text !== 'string' || typeof edit.new_text !== 'string')) return false;
        title = '修改文件';
        edits = args.edits;
      } else {
        return false;
      }

      const preview = document.createElement('div');
      preview.className = 'patch-preview';
      const target = document.createElement('div');
      target.className = 'patch-target';
      target.textContent = `${title} · ${args.path}`;
      preview.append(target);
      for (const [index, edit] of edits.entries()) {
        const group = document.createElement('section');
        group.className = 'patch-edit';
        const heading = document.createElement('div');
        heading.className = 'patch-heading';
        heading.textContent = edit.heading || `第 ${index + 1} 处修改`;
        if (typeof edit.old_text === 'string') {
          const removedLabel = document.createElement('div');
          removedLabel.className = 'patch-label patch-removed-label';
          removedLabel.textContent = '删除';
          const removed = document.createElement('pre');
          removed.className = 'patch-code patch-removed';
          removed.textContent = edit.old_text;
          group.append(heading, removedLabel, removed);
        } else {
          group.append(heading);
        }
        const addedLabel = document.createElement('div');
        addedLabel.className = 'patch-label patch-added-label';
        addedLabel.textContent = edit.old_text === undefined ? '内容' : '新增';
        const added = document.createElement('pre');
        added.className = 'patch-code patch-added';
        added.textContent = edit.new_text;
        group.append(addedLabel, added);
        preview.append(group);
      }
      container.append(preview);
      return true;
    }

    function appendApprovalOperation(container, operation) {
      if (appendFileApproval(container, operation)) return;
      const code = document.createElement('div');
      code.className = 'command';
      code.textContent = typeof operation === 'string' ? operation : '审批内容不可用';
      container.append(code);
    }

    window.addEventListener('scroll', () => {
      if (isNearPageEnd()) {
        followTimeline = true;
        $('jumpLatest').hidden = true;
      } else if (window.scrollY > 0) {
        followTimeline = false;
      }
    }, {passive: true});

    $('jumpLatest').addEventListener('click', () => {
      followTimeline = true;
      $('jumpLatest').hidden = true;
      timeline.lastElementChild?.scrollIntoView({block: 'end', behavior: scrollBehavior()});
    });

    function readPreferences() {
      try {
        const value = JSON.parse(localStorage.getItem(preferenceKey) || '{}');
        return value && typeof value === 'object' && !Array.isArray(value) ? value : {};
      } catch { return {}; }
    }

    function baseUrlIsSafeToPersist(value) {
      try {
        const url = new URL(value);
        if (!['http:', 'https:'].includes(url.protocol)
          || url.username || url.password || url.hash
          || /[\u0000-\u001f\u007f]/.test(value)) return false;
        const sensitiveKeys = new Set([
          'apikey', 'xapikey', 'key', 'accesskey', 'privatekey', 'token',
          'apitoken', 'accesstoken', 'refreshtoken', 'bearertoken',
          'authorization', 'auth', 'secret', 'secretkey', 'clientsecret',
          'password', 'credential', 'signature', 'sig', 'subscriptionkey'
        ]);
        const sensitiveSuffixes = [
          'apikey', 'accesskey', 'token', 'secret', 'password',
          'credential', 'signature', 'authorization'
        ];
        for (const key of url.searchParams.keys()) {
          const normalized = key.toLowerCase().replace(/[^a-z0-9]/g, '');
          if (sensitiveKeys.has(normalized)
            || sensitiveSuffixes.some((suffix) => normalized.endsWith(suffix))) return false;
        }
        return true;
      } catch { return false; }
    }

    function savePreferences() {
      const preferences = {};
      for (const id of preferenceIds) {
        preferences[id] = $(id).value;
      }
      if (!baseUrlIsSafeToPersist(preferences.baseUrl)) delete preferences.baseUrl;
      try { localStorage.setItem(preferenceKey, JSON.stringify(preferences)); } catch {}
    }

    function setProviderFields() {
      document.querySelectorAll('.custom-field').forEach((field) => {
        field.hidden = $('provider').value !== 'custom';
      });
      const option = $('provider').selectedOptions[0];
      $('apiKeyEnv').placeholder = option?.dataset.apiKeyEnv || 'MY_PROVIDER_API_KEY';
    }

    function addEvent(title, body, className = '') {
      if (timeline.querySelector('.empty')) timeline.replaceChildren();
      const card = document.createElement('article');
      card.className = `event ${className}`;
      const top = document.createElement('div');
      top.className = 'event-top';
      top.textContent = title;
      const content = document.createElement('div');
      content.className = 'event-body';
      if (typeof body === 'string') content.textContent = body;
      else content.append(body);
      card.append(top, content);
      timeline.append(card);
      if (followTimeline) {
        requestAnimationFrame(() => {
          if (followTimeline) card.scrollIntoView({block: 'nearest', behavior: scrollBehavior()});
        });
      } else {
        $('jumpLatest').hidden = false;
      }
      return content;
    }

    async function loadProviders() {
      const response = await fetch('/api/providers');
      const items = await response.json();
      $('provider').replaceChildren(...items.map((item) => {
        const option = document.createElement('option');
        option.value = item.id;
        option.textContent = item.name;
        option.dataset.model = item.default_model;
        option.dataset.apiKeyEnv = item.api_key_env;
        option.dataset.credentialRequired = String(item.credential_required);
        option.dataset.credentialConfigured = String(item.credential_configured === true);
        option.dataset.sdkModule = item.sdk_module;
        option.dataset.sdkAvailable = String(item.sdk_available);
        return option;
      }));
      $('provider').add(new Option('自定义兼容 API', 'custom'));
      const preferences = readPreferences();
      if (!editedSettingsBeforeProviderLoad.has('provider')
          && [...$('provider').options].some((option) => option.value === preferences.provider)) {
        $('provider').value = preferences.provider;
      }
      if (!editedSettingsBeforeProviderLoad.has('model')) {
        $('model').value = typeof preferences.model === 'string'
          ? preferences.model
          : ($('provider').selectedOptions[0]?.dataset.model || '');
      }
      for (const id of ['workspace', 'maxCalls', 'commandTimeout', 'baseUrl', 'apiKeyEnv', 'sandboxImage']) {
        if (!editedSettingsBeforeProviderLoad.has(id) && typeof preferences[id] === 'string') {
          $(id).value = preferences[id];
        }
      }
      if ($('baseUrl').value && !baseUrlIsSafeToPersist($('baseUrl').value)) {
        $('baseUrl').value = '';
        savePreferences();
      }
      if (!networkEditedBeforeProviderLoad) $('sandboxNetwork').checked = false;
      $('networkStatus').textContent = $('sandboxNetwork').checked ? '已允许' : '关闭';
      setProviderFields();
      $('advancedSettings').open = $('provider').value === 'custom';
      updateProviderReadiness();
      providerSettingsLoaded = true;
      $('runButton').disabled = false;
    }

    function updateProviderReadiness() {
      const option = $('provider').selectedOptions[0];
      const status = $('providerReadiness');
      if (!option || option.value === 'custom') {
        const envName = $('apiKeyEnv').value.trim();
        status.textContent = envName
          ? `自定义 Provider 使用 ${envName}；请在启动 Web 服务前设置它，并重启服务。`
          : '自定义 Provider 默认读取 OPENAI_API_KEY；可在高级设置中覆盖变量名。';
        return;
      }
      const envOverride = $('apiKeyEnv').value.trim();
      const envName = envOverride || option.dataset.apiKeyEnv;
      if (option.dataset.sdkAvailable === 'false') {
        status.textContent = `缺少 ${option.dataset.sdkModule} SDK；请安装对应 Provider 依赖并重启服务。`;
      } else if (option.dataset.credentialRequired === 'false') {
        status.textContent = '此 Provider 不需要 API Key；请确认本机服务已启动。';
      } else if (envOverride && envOverride !== option.dataset.apiKeyEnv) {
        status.textContent = `将从 ${envName} 读取 API Key；请确保该变量存在于 Web 服务进程环境中。`;
      } else if (option.dataset.credentialConfigured === 'true') {
        status.textContent = `${envName} 已设置（尚未验证密钥是否有效）。`;
      } else {
        status.textContent = `未设置 ${envName}；设置后重启 Web 服务。`;
      }
    }

    async function loadHistory() {
      const response = await fetch('/api/runs');
      if (!response.ok) return;
      const items = await response.json();
      $('historyList').replaceChildren(...items.map((item) => {
        const row = document.createElement('div');
        row.className = 'history-row';
        const button = document.createElement('button');
        button.className = 'history-item';
        button.dataset.runId = item.run_id;
        button.textContent = `${runStatusLabels[item.exit_status] || item.exit_status || '恢复点'} · ${item.task || '(无任务说明)'}`;
        button.title = item.task;
        button.onclick = () => showSavedRun(item.run_id);
        const removeButton = document.createElement('button');
        removeButton.className = 'history-delete';
        removeButton.dataset.runId = item.run_id;
        removeButton.textContent = '删除';
        removeButton.title = item.exit_status === 'running' || item.exit_status === 'waiting_approval'
          ? '运行结束后可删除'
          : '删除本地会话及其恢复记录';
        removeButton.setAttribute('aria-label', `删除会话及恢复记录：${item.task || item.run_id}`);
        removeButton.disabled = item.exit_status === 'running' || item.exit_status === 'waiting_approval';
        removeButton.onclick = async (event) => {
          event.stopPropagation();
          if (!window.confirm('删除这条会话及其所有恢复记录？此操作不可撤销。')) return;
          removeButton.disabled = true;
          try {
            const response = await fetch(`/api/runs/${item.run_id}`, {method: 'DELETE'});
            const result = await response.json();
            if (!response.ok) throw new Error(result.detail || '删除会话失败');
            if (result.deleted_run_ids?.includes(currentRun)) {
              currentRun = null;
              $('runId').textContent = '';
              setRunStatus('deleted');
              $('apiCount').textContent = '0';
              $('toolCount').textContent = '0';
              $('tokenUsage').textContent = '— / —';
              $('task').value = '';
              $('changesButton').disabled = true;
              $('changesPanel').textContent = '选中或运行一个任务后查看 Git 差异。';
              timeline.replaceChildren();
            }
            await loadHistory();
          } catch (error) {
            addEvent('无法删除会话', error.message);
            removeButton.disabled = false;
          }
        };
        row.append(button, removeButton);
        return row;
      }));
    }

    async function loadHealth() {
      const image = $('sandboxImage').value.trim() || 'python:3.12-slim';
      const response = await fetch(`/api/health?image=${encodeURIComponent(image)}`);
      if (!response.ok) throw new Error(`Sandbox 状态请求失败 (${response.status})`);
      const health = await response.json();
      $('healthText').textContent = health.docker_available
        ? `Docker ${health.docker_version} · ${health.image_available ? '镜像已缓存' : '镜像待准备'}`
        : 'Docker 未就绪';
      $('healthDot').classList.toggle('live', health.docker_available);
      $('dockerStatus').textContent = !health.docker_available
        ? 'Docker 不可用'
        : (health.image_available ? '已缓存' : '需准备');
      if (!imagePullActive) {
        $('pullImage').disabled = !health.docker_available || health.image_available;
        $('pullImage').textContent = health.image_available ? '已缓存' : '准备';
      }
    }

    async function showSavedRun(runId) {
      const response = await fetch(`/api/runs/${runId}`);
      if (!response.ok) return;
      const record = await response.json();
      $('task').value = record.task || '';
      $('workspace').value = record.workspace || '';
      $('model').value = record.model || '';
      if (record.config?.provider && $('provider').querySelector(`[value="${record.config.provider}"]`)) {
        $('provider').value = record.config.provider;
      }
      const savedBaseUrl = record.config?.base_url || '';
      $('baseUrl').value = baseUrlIsSafeToPersist(savedBaseUrl) ? savedBaseUrl : '';
      $('apiKeyEnv').value = record.config?.api_key_env || '';
      $('maxCalls').value = String(record.config?.max_calls ?? 20);
      $('commandTimeout').value = String(record.config?.command_timeout_seconds ?? 120);
      document.querySelectorAll('.custom-field').forEach((field) => {
        field.hidden = $('provider').value !== 'custom';
      });
      updateProviderReadiness();
      followTimeline = false;
      $('jumpLatest').hidden = true;
      timeline.replaceChildren();
      for (const message of record.messages || []) {
        if (message.role === 'user' && message.content) addEvent('用户消息', message.content);
        if (message.role === 'assistant' && message.tool_calls) {
          for (const call of message.tool_calls) {
            const label = call.function.name === 'submit_plan' ? '任务计划'
              : call.function.name === 'update_plan' ? '计划进度' : `工具调用 · ${call.function.name}`;
            addEvent(label, call.function.arguments);
          }
        }
        if (message.role === 'tool' && message.content) {
          addEvent(message.recovery_interrupted ? '恢复占位结果 · 执行状态未知' : '工具结果', message.content);
        }
      }
      followTimeline = true;
      requestAnimationFrame(() => {
        const lastEvent = timeline.lastElementChild;
        if (lastEvent) {
          lastEvent.scrollIntoView({block: 'end', behavior: scrollBehavior()});
        }
      });
      setRunStatus(record.exit_status || 'interrupted');
      $('apiCount').textContent = record.api_calls || 0;
      $('toolCount').textContent = record.tool_calls || 0;
      $('tokenUsage').textContent = formatUsage(record.usage);
      $('runId').textContent = runId.slice(0, 8);
      currentRun = runId;
      $('changesButton').disabled = false;
      if (record.resumed_by) {
        const openChild = document.createElement('button');
        openChild.className = 'primary';
        openChild.textContent = '打开后续运行';
        openChild.onclick = () => showSavedRun(record.resumed_by);
        addEvent('后续运行', openChild);
      } else if (record.exit_status !== 'project_done') {
        const resume = document.createElement('button');
        resume.className = 'primary';
        resume.textContent = '从此检查点继续';
        resume.onclick = async () => {
          resume.disabled = true;
          const resumed = await fetch(`/api/runs/${runId}/resume`, {method: 'POST'});
          const value = await resumed.json();
          if (!resumed.ok) { addEvent('无法恢复', value.detail || '恢复请求失败'); resume.disabled = false; return; }
          $('runButton').disabled = true;
          $('cancelButton').disabled = false;
          connectRun(value.run_id, value.last_event_id || 0);
        };
        addEvent('恢复任务', resume);
      }
    }

    $('provider').addEventListener('change', () => {
      const option = $('provider').selectedOptions[0];
      $('model').value = option?.dataset.model || '';
      setProviderFields();
      if (option?.value === 'custom') $('advancedSettings').open = true;
      updateProviderReadiness();
      savePreferences();
    });
    $('sandboxNetwork').addEventListener('change', () => {
      if (!providerSettingsLoaded) networkEditedBeforeProviderLoad = true;
      $('networkStatus').textContent = $('sandboxNetwork').checked ? '已允许' : '关闭';
    });
    for (const id of preferenceIds) {
      $(id).addEventListener('input', () => {
        if (!providerSettingsLoaded) editedSettingsBeforeProviderLoad.add(id);
      });
    }
    for (const id of ['workspace', 'model', 'maxCalls', 'commandTimeout', 'baseUrl', 'apiKeyEnv', 'sandboxImage']) {
      $(id).addEventListener('change', savePreferences);
    }
    $('apiKeyEnv').addEventListener('input', updateProviderReadiness);
    $('sandboxImage').addEventListener('change', () => {
      loadHealth().catch(() => {
        $('healthText').textContent = 'Sandbox 状态未知';
        $('dockerStatus').textContent = '无法检查';
        $('pullImage').disabled = true;
      });
    });

    function handleEvent(runId, event) {
      if (event.type === 'run.started') {
        setRunStatus('running');
        $('healthDot').classList.add('live');
      } else if (event.type === 'model.requested') {
        $('apiCount').textContent = event.call;
        addEvent('正在请求模型', `第 ${event.call} 次请求`);
      } else if (event.type === 'assistant.delta') {
        let streamed = streamedAssistantCards.get(runId);
        if (!streamed) {
          const body = addEvent('模型正在回复', '');
          streamed = {body, title: body.parentElement.querySelector('.event-top')};
          streamedAssistantCards.set(runId, streamed);
        }
        streamed.body.textContent += event.text;
      } else if (event.type === 'assistant.message') {
        const streamed = streamedAssistantCards.get(runId);
        if (streamed) {
          streamed.body.textContent = event.content || '';
          streamed.title.textContent = '模型回复';
          streamedAssistantCards.delete(runId);
        } else {
          addEvent('模型回复', event.content);
        }
      } else if (event.type === 'context.compacted') {
        addEvent('已压缩较早上下文', `移除 ${event.removed_messages} 条旧消息（${event.removed_assistant_turns} 轮）；省略 ${event.omitted_large_tool_turns || 0} 轮大工具调用及结果；裁剪 ${event.clipped_tool_messages} 条大工具结果。模型上下文 ${event.source_bytes} → ${event.context_bytes} 字节；完整轨迹仍保留在本地。`);
      } else if (event.type === 'model.usage') {
        $('tokenUsage').textContent = `${event.totals.input_tokens} / ${event.totals.output_tokens}`;
      } else if (event.type === 'tool.started') {
        $('toolCount').textContent = Number($('toolCount').textContent) + 1;
        let args = event.arguments;
        try { args = JSON.stringify(JSON.parse(args), null, 2); } catch {}
        addEvent(`工具调用 · ${event.name}`, args);
      } else if (event.type === 'approval.requested' || event.type === 'plan.requested') {
        setRunStatus('waiting_approval');
        const content = document.createElement('div');
        const planReview = event.type === 'plan.requested';
        if (planReview) {
          const summary = document.createElement('p');
          summary.textContent = event.summary;
          const steps = document.createElement('ol');
          for (const [index, step] of (event.steps || []).entries()) {
            const item = document.createElement('li');
            item.dataset.stepId = String(index + 1);
            item.dataset.status = 'pending';
            item.textContent = `待开始 · ${step}`;
            steps.append(item);
          }
          planStepLists.set(runId, steps);
          content.append(summary, steps);
        } else {
          const operationDetails = document.createElement('div');
          operationDetails.className = 'approval-operation';
          if (event.operation_ref) {
            const loading = document.createElement('p');
            loading.setAttribute('role', 'status');
            loading.textContent = '正在加载完整操作内容…';
            operationDetails.append(loading);
          } else {
            appendApprovalOperation(operationDetails, event.operation);
          }
          content.append(operationDetails);
        }
        const detail = document.createElement('div');
        detail.textContent = event.workspace;
        const actions = document.createElement('div');
        actions.className = 'approval-actions';
        const allow = document.createElement('button');
        allow.className = 'allow'; allow.textContent = planReview ? '批准计划并继续' : '批准并执行';
        const deny = document.createElement('button');
        deny.className = 'deny'; deny.textContent = '拒绝';
        allow.disabled = !planReview && Boolean(event.operation_ref);
        const resolve = async (approved) => {
          allow.disabled = deny.disabled = true;
          setRunStatus('running');
          try {
            const response = await fetch(`/api/runs/${runId}/approvals/${encodeURIComponent(event.tool_call_id)}`, {
              method: 'POST', headers: {'Content-Type': 'application/json'},
              body: JSON.stringify({approved})
            });
            if (!response.ok) throw new Error(`审批请求失败 (${response.status})`);
            cardTitle.textContent = approved ? '已批准执行' : '已拒绝';
            approvalCards.delete(event.tool_call_id);
          } catch (error) {
            allow.disabled = deny.disabled = false;
            setRunStatus('waiting_approval');
            addEvent('审批未送达', error.message);
          }
        };
        allow.onclick = () => resolve(true); deny.onclick = () => resolve(false);
        actions.append(allow, deny); content.append(detail, actions);
        const body = addEvent(planReview ? '等待计划审阅' : '等待操作审批', content, 'approval');
        body.dataset.toolCallId = String(event.tool_call_id || '');
        const cardTitle = body.parentElement.querySelector('.event-top');
        approvalCards.set(event.tool_call_id, {cardTitle, allow, deny});
        if (!planReview && event.operation_ref) {
          const operationDetails = content.querySelector('.approval-operation');
          fetch(`/api/runs/${runId}/approvals/${encodeURIComponent(event.tool_call_id)}`)
            .then(async (response) => {
              if (!response.ok) throw new Error(`读取审批内容失败 (${response.status})`);
              return response.json();
            })
            .then((details) => {
              if (!approvalCards.has(event.tool_call_id)) return;
              operationDetails.replaceChildren();
              appendApprovalOperation(operationDetails, details.operation);
              allow.disabled = false;
            })
            .catch((error) => {
              if (!approvalCards.has(event.tool_call_id)) return;
              operationDetails.textContent = `完整操作内容无法加载（${error.message}）。为避免未审阅就执行，请拒绝此操作。`;
              allow.disabled = true;
            });
        }
      } else if (event.type === 'plan.updated') {
        const list = planStepLists.get(runId);
        const statusLabels = {pending: '待开始', in_progress: '进行中', completed: '已完成'};
        if (list) {
          for (const step of event.steps || []) {
            const item = [...list.children].find((entry) => entry.dataset.stepId === String(step.id));
            if (!item) continue;
            item.dataset.status = step.status;
            item.textContent = `${statusLabels[step.status] || '未知'} · ${step.step}`;
          }
        }
        addEvent('计划进度', (event.steps || []).map((step) =>
          `${step.id}. ${statusLabels[step.status] || '未知'} · ${step.step}`
        ).join('\n'));
      } else if (event.type === 'approval.expired') {
        setRunStatus('running');
        const approval = approvalCards.get(event.tool_call_id);
        if (approval) {
          approval.allow.disabled = approval.deny.disabled = true;
          approval.cardTitle.textContent = '审批超时，按拒绝处理';
          approvalCards.delete(event.tool_call_id);
        }
      } else if (event.type === 'tool.finished') {
        const result = {...event.result};
        if (toolOutputCards.has(event.tool_call_id) && typeof result.output === 'string') {
          result.output = `命令输出已在上方实时显示（${result.output.length} 个字符）。`;
        }
        addEvent(`工具结果 · ${event.name}`, JSON.stringify(result, null, 2));
        toolOutputCards.delete(event.tool_call_id);
      } else if (event.type === 'tool.output') {
        let output = toolOutputCards.get(event.tool_call_id);
        if (!output) {
          output = document.createElement('pre');
          output.className = 'tool-output';
          addEvent(`命令实时输出 · ${event.name}`, output);
          toolOutputCards.set(event.tool_call_id, output);
        }
        output.textContent += event.chunk;
      } else if (event.type === 'run.finished') {
        const streamed = streamedAssistantCards.get(runId);
        if (streamed) {
          streamed.title.textContent = event.exit_status === 'project_done'
            ? '模型回复'
            : '模型回复（未完成）';
          streamedAssistantCards.delete(runId);
        }
        for (const approval of approvalCards.values()) {
          approval.allow.disabled = approval.deny.disabled = true;
          approval.cardTitle.textContent = event.exit_status === 'cancelled'
            ? '任务已取消，操作未执行'
            : '任务已结束，操作未执行';
        }
        approvalCards.clear();
        setRunStatus(event.exit_status);
        $('tokenUsage').textContent = formatUsage(event.usage);
        $('healthDot').classList.remove('live');
        $('runButton').disabled = false;
        $('cancelButton').disabled = true;
        if (event.summary) addEvent('任务总结', event.summary);
        if (event.error) addEvent('任务未能继续', event.error);
        loadHistory().catch(() => {});
      } else if (event.type === 'run.error') {
        const streamed = streamedAssistantCards.get(runId);
        if (streamed) {
          streamed.title.textContent = '模型回复（请求中断）';
          streamedAssistantCards.delete(runId);
        }
        for (const approval of approvalCards.values()) {
          approval.allow.disabled = approval.deny.disabled = true;
          approval.cardTitle.textContent = '运行失败，操作未执行';
        }
        approvalCards.clear();
        addEvent('运行错误', event.message);
        setRunStatus('internal_error');
        $('tokenUsage').textContent = formatUsage(event.usage);
        $('runButton').disabled = false;
        $('cancelButton').disabled = true;
        $('healthDot').classList.remove('live');
        loadHistory().catch(() => {});
      } else if (event.type === 'event.truncated') {
        addEvent('事件内容较大，已收起', event.message || '完整内容保存在本地运行记录中。');
      } else if (event.type === 'stream.gap') {
        addEvent('实时事件部分过期', '已从最近保留的事件继续；完整工具轨迹可在任务记录中查看。');
      }
    }

    function connectRun(runId, lastEventId = 0) {
      currentRun = runId; $('runId').textContent = runId.slice(0, 8);
      $('changesButton').disabled = false;
      if (currentStream) currentStream.close();
      const stream = new EventSource(`/api/runs/${runId}/events?after=${lastEventId}`);
      currentStream = stream;
      stream.onmessage = (message) => {
        const event = JSON.parse(message.data);
        if (event.type === 'stream.closed') { stream.close(); return; }
        handleEvent(runId, event);
      };
      stream.onerror = () => {
        $('healthText').textContent = '事件流断开，正在重连';
      };
    }

    const workspaceBrowse = $('workspaceBrowse');
    if (workspaceBrowse && window.mycodexDesktop?.pickWorkspace) {
      workspaceBrowse.hidden = false;
      workspaceBrowse.addEventListener('click', async () => {
        try {
          const selected = await window.mycodexDesktop.pickWorkspace();
          if (selected) {
            $('workspace').value = selected;
            $('workspace').dispatchEvent(new Event('input', { bubbles: true }));
          }
        } catch (error) {
          addEvent('文件夹选择失败', error.message);
        }
      });
    }

    $('runButton').addEventListener('click', async () => {
      const task = $('task').value.trim();
      if (!$('workspace').reportValidity()) return;
      if (!$('maxCalls').reportValidity() || !$('commandTimeout').reportValidity()) return;
      if (!task) {
        $('task').setCustomValidity('请填写任务目标。');
        $('task').reportValidity();
        return;
      }
      $('runButton').disabled = true;
      $('apiCount').textContent = '0'; $('toolCount').textContent = '0'; $('tokenUsage').textContent = '— / —';
      setRunStatus('starting');
      $('cancelButton').disabled = true;
      timeline.replaceChildren();
      toolOutputCards.clear();
      const provider = $('provider').value;
      const payload = {
        task, workspace: $('workspace').value.trim(), provider,
        model: $('model').value.trim(), sandbox_image: $('sandboxImage').value.trim(),
        max_calls: Number($('maxCalls').value),
        command_timeout_seconds: Number($('commandTimeout').value),
        base_url: $('baseUrl').value.trim() || null,
        api_key_env: $('apiKeyEnv').value.trim() || null,
        sandbox_network: $('sandboxNetwork').checked
      };
      try {
        const response = await fetch('/api/runs', {
          method: 'POST', headers: {'Content-Type': 'application/json'},
          body: JSON.stringify(payload)
        });
        const data = await response.json();
        if (!response.ok) throw new Error(data.detail || '请求失败');
        currentRun = data.run_id;
        $('cancelButton').disabled = false;
        connectRun(currentRun);
      } catch (error) {
        addEvent('无法启动', error.message);
        setRunStatus('error'); $('runButton').disabled = false;
      }
    });
    $('task').addEventListener('input', () => $('task').setCustomValidity(''));

    $('cancelButton').addEventListener('click', async () => {
      if (!currentRun) return;
      $('cancelButton').disabled = true;
      setRunStatus('cancelling');
      try {
        const response = await fetch(`/api/runs/${currentRun}/cancel`, {method: 'POST'});
        if (!response.ok) throw new Error(`取消请求失败 (${response.status})`);
      } catch (error) {
        addEvent('无法取消', error.message);
        $('cancelButton').disabled = false;
      }
    });

    $('changesButton').addEventListener('click', async () => {
      if (!currentRun) return;
      const response = await fetch(`/api/runs/${currentRun}/changes`);
      const data = await response.json();
      const panel = $('changesPanel');
      panel.replaceChildren();
      if (!response.ok) { panel.textContent = data.detail || '读取差异失败'; return; }
      if (!data.is_git) { panel.textContent = '当前工作区不是 Git 仓库。'; return; }
      const list = document.createElement('ul'); list.className = 'file-list';
      for (const file of data.files) { const li = document.createElement('li'); li.textContent = file; list.append(li); }
      panel.append(list);
      if (!data.files.length) { panel.textContent = '没有检测到工作区变更。'; return; }
      const pre = document.createElement('pre'); pre.className = 'diff-view'; pre.textContent = data.diff || '没有可展示的文本差异。'; panel.append(pre);
    });

    $('pullImage').addEventListener('click', async () => {
      const button = $('pullImage');
      const imageInput = $('sandboxImage');
      imagePullActive = true;
      button.disabled = true;
      button.textContent = '准备中';
      imageInput.disabled = true;
      const output = document.createElement('pre');
      output.className = 'tool-output';
      output.setAttribute('aria-live', 'polite');
      addEvent('Sandbox 镜像拉取', output);
      try {
        const response = await fetch('/api/sandbox/images/pull', {
          method: 'POST', headers: {'Content-Type': 'application/json'},
          body: JSON.stringify({image: $('sandboxImage').value.trim()})
        });
        if (!response.ok || !response.body) {
          const result = await response.json();
          throw new Error(result.detail || '无法开始镜像拉取');
        }
        const reader = response.body.getReader();
        const decoder = new TextDecoder();
        let buffer = '';
        let result = null;
        const handleFrame = (frame) => {
          const data = frame.split('\n')
            .filter((line) => line.startsWith('data:'))
            .map((line) => line.slice(5).trimStart())
            .join('\n');
          if (!data) return;
          const event = JSON.parse(data);
          if (event.type === 'image.pull.output') {
            button.textContent = '下载中';
            output.textContent += event.chunk;
            output.scrollTop = output.scrollHeight;
          } else if (event.type === 'image.pull.finished') {
            result = event;
          }
        };
        while (true) {
          const {value, done} = await reader.read();
          buffer += decoder.decode(value || new Uint8Array(), {stream: !done});
          let boundary;
          while ((boundary = buffer.indexOf('\n\n')) !== -1) {
            handleFrame(buffer.slice(0, boundary));
            buffer = buffer.slice(boundary + 2);
          }
          if (done) break;
        }
        if (buffer.trim()) handleFrame(buffer);
        if (!result) throw new Error('镜像拉取事件流意外结束');
        if (result.truncated) output.textContent += '\n[镜像拉取输出已截断，已保留前 256 KiB]';
        if (result.error) output.textContent += `\n${result.error}`;
        output.setAttribute('aria-label', result.ok ? 'Sandbox 镜像准备完成' : 'Sandbox 镜像准备失败');
        $('healthText').textContent = result.ok ? 'Sandbox 镜像已准备' : (result.error || '镜像准备失败');
      } catch (error) {
        output.textContent += `\n${error.message}`;
        output.setAttribute('aria-label', 'Sandbox 镜像准备失败');
      } finally {
        imagePullActive = false;
        imageInput.disabled = false;
        loadHealth().catch(() => {
          button.disabled = false;
          button.textContent = '重试';
        });
      }
    });

    $('newTask').onclick = () => {
      if (activeRunStatuses.has($('stateBadge').dataset.status)
        && !window.confirm('当前任务仍在启动、运行、等待审批或取消处理中。离开工作台不会停止任务。仍要离开当前面板吗？')) {
        return;
      }
      location.reload();
    };
    loadProviders().then(() => {
      loadHealth().catch((error) => {
        $('healthText').textContent = `Sandbox 状态未知：${error.message}`;
        $('healthDot').classList.remove('live');
        $('dockerStatus').textContent = '无法检查';
        $('pullImage').disabled = true;
        $('pullImage').textContent = '不可用';
      });
    }).catch((error) => {
      $('providerReadiness').textContent = `Provider 配置加载失败：${error.message}`;
      addEvent('服务连接失败', error.message);
    });
    loadHistory().catch(() => {});
