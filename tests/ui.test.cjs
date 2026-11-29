'use strict';

// Exercise the shipped inline script with deterministic DOM, storage and fetch
// doubles. Visual layout is checked separately in a browser; no npm install is
// needed for these request, draft, recovery and rendering regressions.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

const html = fs.readFileSync(path.join(__dirname, '../app/index.html'), 'utf8');
const source = html.split('<script>')[1].split('</script>')[0];
const tick = () => new Promise(resolve => setImmediate(resolve));
const TASKS = [
  {id: 'a', objective: 'Task A', status: 'running'},
  {id: 'b', objective: 'Task B', status: 'paused'},
];

class Element {
  constructor(id) {
    this.id = id;
    this.value = '';
    this.textContent = '';
    this.dataset = {};
    this.children = [];
    this.disabled = false;
    this.className = '';
    this.attributes = {};
    this.scrollHeight = 0;
    this.scrollTop = 0;
    this.clientHeight = 0;
    this.listeners = {};
    this.content = {cloneNode: () => new Element('welcome-content')};
  }
  append(...children) { this.children.push(...children); }
  prepend(...children) { this.children.unshift(...children); }
  replaceChildren(...children) { this.children = children; }
  setAttribute(key, value) { this.attributes[key] = value; }
  querySelectorAll(selector) { return selector === '[data-example]' ? this.exampleButtons || [] : []; }
  addEventListener(name, listener) { this.listeners[name] = listener; }
  focus() {}
}

function response(body, status = 200) {
  return {
    ok: status < 400, status,
    json: async () => body,
    text: async () => String(body),
  };
}

function idleResponse(url) {
  if (url.startsWith('/api/task/')) {
    return response({meta: {objective: url.slice(10), status: 'paused'}, events: []});
  }
  return response({model: {model: 'test'}, tasks: TASKS});
}

function environment({fetch = async url => idleResponse(url), blockedStorage = false, saved = {}} = {}) {
  const elements = new Map(
    [...html.matchAll(/id="([^"]+)"/g)].map(match => [match[1], new Element(match[1])])
  );
  elements.get('hours').value = '10';
  elements.get('events').exampleButtons = [...html.matchAll(/data-example="([^"]+)"/g)].map(match => {
    const element = new Element(match[1]);
    element.dataset.example = match[1];
    return element;
  });
  const controls = ['pause', 'resume', 'stop'].map(action => {
    const element = new Element(action);
    element.dataset.action = action;
    element.disabled = true; // Matches the initial disabled attributes in HTML.
    return element;
  });
  const storage = new Map(Object.entries(saved));
  const context = vm.createContext({
    document: {
      getElementById: id => elements.get(id),
      createElement: id => new Element(id),
      querySelectorAll: () => controls,
    },
    localStorage: {
      getItem(key) {
        if (blockedStorage) throw Error('storage blocked');
        return storage.get(key) ?? null;
      },
      setItem(key, value) {
        if (blockedStorage) throw Error('storage blocked');
        storage.set(key, value);
      },
      removeItem(key) {
        if (blockedStorage) throw Error('storage blocked');
        storage.delete(key);
      },
    },
    fetch, AbortSignal, Date, console, queueMicrotask,
    setInterval() {},
  });
  vm.runInContext(source, context);
  return {
    elements, storage, controls,
    run: code => vm.runInContext(code, context),
    edit(text) {
      elements.get('prompt').value = text;
      elements.get('prompt').listeners.input();
    },
    select(id) {
      vm.runInContext('renderTasks(' + JSON.stringify(TASKS) + ')', context);
      const title = TASKS.find(task => task.id === id).objective;
      elements.get('tasks').children.find(button => button.title === title).onclick();
    },
  };
}

test('connection setup saves only its fields without submitting work or losing the draft', async () => {
  const posts = [];
  const ui = environment({fetch: async (url, options) => {
    if (url === '/api/setup') {
      if (options.method === 'POST') {
        posts.push(JSON.parse(options.body));
        return response({ok: true});
      }
      return response({provider:'lmstudio', api_base:'http://127.0.0.1:1234/v1', preferred_model:'saved-model'});
    }
    return idleResponse(url);
  }});
  await tick();
  ui.edit('Keep this task draft');
  await ui.elements.get('setup-toggle').onclick();
  assert.equal(ui.elements.get('setup-model').value, 'saved-model');
  ui.elements.get('setup-model').value = 'new-model';
  await ui.run('refresh()');
  assert.equal(ui.elements.get('setup-model').value, 'new-model');
  await ui.run('saveSetup()');
  assert.deepEqual(posts, [{provider:'lmstudio', api_base:'http://127.0.0.1:1234/v1', preferred_model:'new-model'}]);
  assert.equal(ui.elements.get('prompt').value, 'Keep this task draft');
});

test('failed connection saves retain the form values and restore the save button', async () => {
  const ui = environment({fetch: async (url, options) => {
    if (url === '/api/setup' && options.method === 'POST') return response({error:'Stop the current task first.'}, 400);
    return idleResponse(url);
  }});
  await tick();
  ui.elements.get('setup-provider').value = 'lmstudio';
  ui.elements.get('setup-url').value = 'http://127.0.0.1:1234/v1';
  ui.elements.get('setup-model').value = 'keep-model';
  await ui.run('saveSetup()');
  assert.equal(ui.elements.get('setup-model').value, 'keep-model');
  assert.equal(ui.elements.get('setup-save').disabled, false);
  assert.match(ui.elements.get('setup-message').textContent, /Stop the current task/);
});

test('first-run model errors open guided setup and a ready model hides it', async () => {
  let ready = false;
  const ui = environment({fetch: async url => {
    if (url === '/api/setup') return response({provider:'lmstudio', api_base:'http://127.0.0.1:1234/v1', preferred_model:''});
    return response({model: ready ? {model:'ready-model'} : {error:'No loaded model'}, tasks:[]});
  }});
  await tick();
  assert.equal(ui.elements.get('setup-panel').hidden, false);
  assert.equal(ui.elements.get('setup-panel').open, true);
  assert.match(ui.elements.get('setup-message').textContent, /Start your model server/);
  assert.match(ui.elements.get('setup-message').title, /No loaded model/);
  ready = true;
  await ui.run('refresh()');
  assert.equal(ui.elements.get('setup-panel').hidden, true);
});

test('finished tasks cannot be paused or stopped through the controls', async () => {
  const ui = environment();
  await tick();
  assert.ok(ui.controls.every(button => button.disabled));
  ui.run("selected = 'a'; taskHeading('Finished task', 'completed')");
  assert.equal(ui.controls.find(button => button.dataset.action === 'pause').disabled, true);
  assert.equal(ui.controls.find(button => button.dataset.action === 'stop').disabled, true);
  assert.equal(ui.controls.find(button => button.dataset.action === 'resume').disabled, false);
  ui.run("taskHeading('Running task', 'running')");
  assert.equal(ui.controls.find(button => button.dataset.action === 'pause').disabled, false);
  assert.equal(ui.controls.find(button => button.dataset.action === 'stop').disabled, false);
});

test('model connection problems remain visible outside the mobile-hidden sidebar', async () => {
  let ready = false;
  const ui = environment({fetch: async () => response({
    model: ready ? {model: 'test'} : {error: 'No loaded model'}, tasks: [],
  })});
  await tick();
  assert.match(ui.elements.get('connection-notice').textContent, /Model unavailable/);
  ready = true;
  await ui.run('refresh()');
  assert.equal(ui.elements.get('connection-notice').textContent, '');
});

test('saved progress is readable and script outputs are shown in their folder', async () => {
  const posts = [];
  const ui = environment({fetch: async (url, options) => {
    if (options.method === 'POST') {
      posts.push([url, JSON.parse(options.body)]);
      return response({ok: true});
    }
    if (url.startsWith('/api/task/')) return response({
      meta: {status: 'completed'}, events: [], task_folder: 'C:\\demo',
      progress: {stage: 'Verified', completed: ['Built the app'], next_actions: ['Review results']},
      result: {summary: 'Done', verification: 'Tests passed', files: [{path: 'C:\\demo\\app.py'}]},
    });
    return idleResponse(url);
  }});
  await tick();
  ui.run("selected = 'a'");
  await ui.run('renderSelectedTask()');
  assert.match(ui.elements.get('progress').textContent, /Next steps:\n• Review results/);
  assert.match(ui.elements.get('progress').textContent, /Verification: Tests passed/);
  assert.equal(ui.elements.get('outputs').children[0].textContent, 'Show app.py in folder');
  await ui.elements.get('open-folder').onclick();
  assert.equal(posts[0][0], '/api/folder');
  assert.equal(posts[0][1].id, 'a');
});

test('budgets accept 50 hours and reject empty, non-finite and out-of-range values', async () => {
  const ui = environment();
  await tick();
  for (const value of ['0.1', '10', '50', '72']) {
    ui.elements.get('hours').value = value;
    assert.equal(ui.run('readHours()'), Number(value));
  }
  for (const value of ['', '-1', '73', 'Infinity', 'invalid']) {
    ui.elements.get('hours').value = value;
    assert.throws(() => ui.run('readHours()'), /0.1 to 72/);
  }
});

test('the project-review preset fills a saved draft without starting work or changing the time limit', async () => {
  let posts = 0;
  const ui = environment({fetch: async (url, options) => {
    if (options.method === 'POST') posts++;
    return idleResponse(url);
  }});
  await tick();
  ui.elements.get('hours').value = '50';
  ui.elements.get('hours').listeners.input();
  ui.elements.get('events').exampleButtons.find(button => button.dataset.example === 'review').onclick();
  assert.match(ui.elements.get('prompt').value, /Review \[full project folder path\]/);
  assert.match(ui.elements.get('prompt').value, /read-only source inspection/);
  assert.match(ui.elements.get('prompt').value, /Save findings\.md/);
  assert.equal(ui.elements.get('hours').value, '50');
  assert.equal(ui.storage.get('task-continuity-draft:new'), ui.elements.get('prompt').value);
  const restored = environment({saved: Object.fromEntries(ui.storage)});
  assert.equal(restored.elements.get('prompt').value, ui.elements.get('prompt').value);
  assert.equal(restored.elements.get('hours').value, '50');
  assert.match(ui.elements.get('notice').textContent, /Replace \[bracketed details\]/);
  assert.equal(ui.run('selected'), null);
  assert.equal(posts, 0);
});

test('choosing an example preserves an existing draft and its time limit', async () => {
  const ui = environment();
  await tick();
  ui.edit('A project I am still describing');
  ui.elements.get('hours').value = '50';
  ui.elements.get('events').exampleButtons.find(button => button.dataset.example === 'review').onclick();
  assert.equal(ui.elements.get('prompt').value, 'A project I am still describing');
  assert.equal(ui.storage.get('task-continuity-draft:new'), 'A project I am still describing');
  assert.equal(ui.elements.get('hours').value, '50');
  assert.match(ui.elements.get('notice').textContent, /current draft/);
});

test('drafts follow their task, including the separate new-task composer', async () => {
  const ui = environment();
  await tick();
  ui.edit('new goal');
  ui.select('a');
  assert.equal(ui.elements.get('prompt').value, '');
  ui.edit('follow up A');
  ui.select('b');
  ui.edit('follow up B');
  ui.select('a');
  assert.equal(ui.elements.get('prompt').value, 'follow up A');
  ui.run('newTask()');
  assert.equal(ui.elements.get('prompt').value, 'new goal');
  ui.select('b');
  assert.equal(ui.elements.get('prompt').value, 'follow up B');
  assert.equal(ui.storage.get('task-continuity-draft:a'), 'follow up A');
  assert.equal(ui.storage.get('task-continuity-draft:b'), 'follow up B');
});

test('blocked browser storage still preserves separate drafts within the tab', async () => {
  const ui = environment({blockedStorage: true});
  await tick();
  ui.edit('new draft');
  ui.select('a');
  ui.edit('A draft');
  ui.run('newTask()');
  assert.equal(ui.elements.get('prompt').value, 'new draft');
  ui.select('a');
  assert.equal(ui.elements.get('prompt').value, 'A draft');
});

test('reload restores the selected task draft and migrates the legacy single draft', async () => {
  const ui = environment({saved: {
    'task-continuity-selected': 'a',
    'task-continuity-draft': 'legacy follow-up',
  }});
  await tick();
  assert.equal(ui.elements.get('prompt').value, 'legacy follow-up');
  assert.equal(ui.storage.get('task-continuity-draft:a'), 'legacy follow-up');
  assert.equal(ui.storage.has('task-continuity-draft'), false);
  const restored = environment({saved: Object.fromEntries(ui.storage)});
  assert.equal(restored.elements.get('prompt').value, 'legacy follow-up');
});

test('successful sends clear the submitted draft and prevent duplicate in-flight sends', async () => {
  let release;
  let posts = 0;
  const ui = environment({fetch: async (url, options) => {
    if (url === '/api/start') {
      posts++;
      assert.equal(JSON.parse(options.body).hours, 50);
      return new Promise(resolve => { release = resolve; });
    }
    return idleResponse(url);
  }});
  await tick();
  ui.edit('a goal');
  ui.elements.get('hours').value = '50';
  const sending = ui.run('send()');
  assert.equal(ui.elements.get('send').attributes['aria-busy'], 'true');
  assert.equal(ui.elements.get('send').textContent, 'Starting…');
  await ui.run('send()');
  assert.equal(posts, 1);
  release(response({id: 'created'}));
  await sending;
  assert.equal(ui.run('selected'), 'created');
  assert.equal(ui.elements.get('prompt').value, '');
  assert.equal(ui.storage.has('task-continuity-draft:new'), false);
  assert.equal(ui.elements.get('send').disabled, false);
  assert.equal(ui.elements.get('send').attributes['aria-busy'], 'false');
  assert.equal(ui.elements.get('send').textContent, 'Send follow-up');
});

test('edits made while starting a task become its unsent follow-up draft', async () => {
  let release;
  const ui = environment({fetch: async url => {
    if (url === '/api/start') return new Promise(resolve => { release = resolve; });
    return idleResponse(url);
  }});
  await tick();
  ui.edit('original goal');
  const sending = ui.run('send()');
  ui.edit('still typing the next instruction');
  release(response({id: 'created'}));
  await sending;
  assert.equal(ui.elements.get('prompt').value, 'still typing the next instruction');
  assert.equal(ui.storage.get('task-continuity-draft:created'), 'still typing the next instruction');
  ui.run('newTask()');
  assert.equal(ui.elements.get('prompt').value, '');
});

test('sending a follow-up never clears a draft in a different selected task', async () => {
  let release;
  const ui = environment({fetch: async url => {
    if (url === '/api/followup') return new Promise(resolve => { release = resolve; });
    return idleResponse(url);
  }});
  await tick();
  ui.select('a');
  await tick();
  ui.edit('send to A');
  const sending = ui.run('send()');
  ui.select('b');
  ui.edit('B is not ready');
  release(response({ok: true}));
  await sending;
  assert.equal(ui.run('selected'), 'b');
  assert.equal(ui.elements.get('prompt').value, 'B is not ready');
  assert.equal(ui.storage.has('task-continuity-draft:a'), false);
});

test('a new-task selection during a send cannot be replaced by its old response', async () => {
  let release;
  const ui = environment({fetch: async url => {
    if (url === '/api/start') return new Promise(resolve => { release = resolve; });
    return idleResponse(url);
  }});
  await tick();
  ui.edit('goal');
  const sending = ui.run('send()');
  ui.run('newTask()');
  release(response({id: 'old-result'}));
  await sending;
  assert.equal(ui.run('selected'), null);
  assert.equal(ui.elements.get('prompt').value, 'goal');
});

test('failed sends keep their draft and restore the send button', async () => {
  const ui = environment({fetch: async url => url === '/api/start'
    ? response({error: 'Task could not start.'}, 400) : idleResponse(url)});
  await tick();
  ui.edit('unfinished goal');
  await ui.run('send()');
  assert.equal(ui.elements.get('prompt').value, 'unfinished goal');
  assert.equal(ui.storage.get('task-continuity-draft:new'), 'unfinished goal');
  assert.equal(ui.elements.get('notice').textContent, 'Task could not start.');
  assert.equal(ui.elements.get('send').disabled, false);
});

test('supervisor token rotation retries a rejected write exactly once', async () => {
  const writes = [];
  const ui = environment({fetch: async (url, options) => {
    if (url === '/api/action') {
      writes.push(options);
      return options.headers['X-Agent-Token'] === 'fresh'
        ? response({ok: true}) : response({error: 'stale'}, 403);
    }
    if (url === '/') return response("let TOKEN = 'fresh'");
    return idleResponse(url);
  }});
  await ui.run("api('/api/action', {id:'a'})");
  assert.equal(writes.length, 2);
  assert.equal(writes[0].body, writes[1].body);
  assert.equal(ui.run('TOKEN'), 'fresh');

  let rejected = 0;
  const denied = environment({fetch: async url => {
    if (url === '/api/action') { rejected++; return response({error: 'denied'}, 403); }
    if (url === '/') return response("let TOKEN = 'another-token'");
    return idleResponse(url);
  }});
  await assert.rejects(denied.run("api('/api/action', {id:'a'})"), /denied/);
  assert.equal(rejected, 2);
});

test('invalid API data is reported without blindly retrying a write', async () => {
  for (const body of [null, [], 'not an object']) {
    let posts = 0;
    const ui = environment({fetch: async url => {
      if (url === '/api/action') { posts++; return response(body); }
      return idleResponse(url);
    }});
    await assert.rejects(ui.run("api('/api/action', {id:'a'})"), /invalid response/);
    assert.equal(posts, 1);
  }
});

test('stale task data and control failures cannot overwrite a new selection', async () => {
  let releaseTask;
  let rejectAction;
  const ui = environment({fetch: async url => {
    if (url === '/api/task/a') return new Promise(resolve => { releaseTask = resolve; });
    if (url === '/api/stop') return new Promise((resolve, reject) => { rejectAction = reject; });
    return idleResponse(url);
  }});
  await tick();
  ui.run("selected='a'; selectionVersion++; taskHeading('A')");
  const loading = ui.run('renderSelectedTask()');
  const stopping = ui.run("action('stop')");
  ui.run("selected='b'; selectionVersion++; taskHeading('B')");
  releaseTask(response({meta: {objective:'old A', status:'running'}, events:[]}));
  rejectAction(Error('old A error'));
  await Promise.all([loading, stopping]);
  assert.equal(ui.elements.get('task-title').textContent, 'B');
  assert.equal(ui.elements.get('notice').textContent, '');
});

test('deleted selections restore the new-task draft without discarding the old one', async () => {
  const ui = environment({saved: {
    'task-continuity-selected': 'missing',
    'task-continuity-draft:missing': 'saved follow-up',
    'task-continuity-draft:new': 'next goal',
  }, fetch: async url => url.startsWith('/api/task/')
    ? response({error: 'Task not found.'}, 404) : idleResponse(url)});
  await tick();
  assert.equal(ui.run('selected'), null);
  assert.equal(ui.elements.get('prompt').value, 'next goal');
  assert.equal(ui.storage.get('task-continuity-draft:missing'), 'saved follow-up');
  assert.match(ui.elements.get('notice').textContent, /no longer exists/);
});

test('unchanged polls retain task and output nodes and hide internal test tasks', async () => {
  const ui = environment({fetch: async url => url.startsWith('/api/task/')
    ? response({meta: {status:'completed'}, events:[], result: {files:[{path:'result.txt'}]}})
    : idleResponse(url)});
  await tick();
  ui.run('renderTasks(' + JSON.stringify([...TASKS, {id:'test',internal_test:true}]) + ')');
  assert.equal(ui.elements.get('tasks').children.length, 2);
  const task = ui.elements.get('tasks').children[0];
  ui.run('renderTasks(' + JSON.stringify(TASKS) + ')');
  assert.equal(ui.elements.get('tasks').children[0], task);
  ui.run("selected='a'; selectionVersion++");
  await ui.run('renderSelectedTask()');
  const output = ui.elements.get('outputs').children[0];
  await ui.run('renderSelectedTask()');
  assert.equal(ui.elements.get('outputs').children[0], output);
});

const RUNS = {
  enabled: true,
  health: {dispatcher_alive: true, running: 1, queued: 2, max_parallel: 2, desktop_lease_held: true},
  providers: [{name: 'lmstudio', allowed: true, max_concurrency: 2, current_limit: 1,
    cooldown_seconds: 0, blocked: 'auth: invalid api key'}],
  runs: [{
    id: 'r1', objective: 'Parallel goal', status: 'running', policy: 'read_only',
    target: 'C:\\project', mode: 'plan', review: true, report: null,
    jobs: [
      {id: 'r1.plan', role: 'planner', title: 'Plan subtasks', state: 'succeeded', attempts: 1, max_attempts: 5},
      {id: 'r1.t01', role: 'worker', sid: 't01', title: 'First', state: 'running', attempts: 1,
        max_attempts: 5, cancel_requested: false},
      {id: 'r1.t01.review', role: 'reviewer', sid: 't01', title: 'First', state: 'blocked', attempts: 0,
        max_attempts: 5, error: 'A dependency did not succeed.'},
    ],
  }],
};

test('parallel runs stay hidden unless the supervisor reports them enabled', async () => {
  const ui = environment();
  await tick();
  assert.equal(ui.elements.get('runs-panel').hidden, true);
});

test('parallel run status shows health, providers and job controls that post real cancels', async () => {
  const posts = [];
  const ui = environment({fetch: async (url, options) => {
    if (options.method === 'POST') {
      posts.push([url, JSON.parse(options.body)]);
      return response({ok: true});
    }
    if (url === '/api/supervisor') return response(RUNS);
    return idleResponse(url);
  }});
  await tick();
  assert.equal(ui.elements.get('runs-panel').hidden, false);
  assert.match(ui.elements.get('runs-health').textContent, /1 running · 2 queued · up to 2 at once/);
  assert.match(ui.elements.get('runs-health').textContent, /exclusive PC control/);
  assert.match(ui.elements.get('runs-summary').textContent, /1 active/);
  assert.match(ui.elements.get('runs-providers').children[0].textContent, /1 of 2 concurrent · blocked: auth/);

  const run = ui.elements.get('runs-list').children[0];
  const head = run.children[0];
  assert.equal(head.children[1].textContent, 'running');
  const rows = run.children.slice(2);
  assert.equal(rows.length, 3);
  assert.equal(rows[0].children.length, 2); // a finished planner has no Stop control
  assert.match(rows[2].children[2].textContent, /dependency did not succeed/);
  assert.equal(rows[2].children.length, 3); // a blocked job cannot be stopped again

  const stop = rows[1].children.at(-1);
  assert.equal(stop.textContent, 'Stop');
  await stop.onclick();
  assert.deepEqual(posts.at(-1), ['/api/supervisor/cancel', {job_id: 'r1.t01'}]);
  await head.children[2].onclick();
  assert.deepEqual(posts.at(-1), ['/api/supervisor/cancel', {run_id: 'r1'}]);
  await ui.elements.get('runs-providers').children[1].onclick();
  assert.deepEqual(posts.at(-1), ['/api/supervisor/clear-provider', {provider: 'lmstudio'}]);
});

test('parallel run metrics show progress, acceptance and only provider-reported tokens', async () => {
  const run = {
    ...RUNS.runs[0], status: 'needs_attention', mode: 'backlog', repair_cycles: 1,
    progress: {jobs: 5, finished: 5, accepted: 1, rejected: 1, stale_reviews: 1, duplicate_submissions: 2},
    usage: {requests: 4, requests_with_usage: 3, total_tokens: 120, complete: false},
    jobs: [
      {id: 'r1.t01.fix1', role: 'repairer', sid: 't01', title: 'First', state: 'succeeded', attempts: 1,
        max_attempts: 5, skipped: true, result_status: 'skipped'},
      {id: 'r1.t02.review', role: 'reviewer', sid: 't02', title: 'Second', state: 'succeeded', attempts: 1,
        max_attempts: 5, passed: false, deterministic: true},
    ],
  };
  const unreported = {...run, id: 'r2', usage: {requests: 2, requests_with_usage: 0, total_tokens: null}};
  const ui = environment({fetch: async (url) => (
    url === '/api/supervisor' ? response({...RUNS, runs: [run, unreported]}) : idleResponse(url))});
  await tick();
  const [first, second] = ui.elements.get('runs-list').children;
  const meta = first.children[1].textContent;
  assert.match(meta, /explicit backlog/);
  assert.match(meta, /up to 1 repair cycle/);
  assert.match(meta, /5 of 5 jobs finished/);
  assert.match(meta, /1 accepted · 1 not accepted/);
  assert.match(meta, /1 stale review/);
  assert.match(meta, /2 duplicate submission/);
  assert.match(meta, /4 model request\(s\) · 120 tokens \(partial\)/);
  assert.match(second.children[1].textContent, /tokens not reported/);
  const rows = first.children.slice(2);
  assert.match(rows[0].children[1].textContent, /skipped \(no repair needed\)/);
  assert.match(rows[1].children[1].textContent, /not passed \(file check\)/);
});

test('starting a parallel run posts the chosen policy and keeps the objective after a refusal', async () => {
  const posts = [];
  let refuse = true;
  const ui = environment({fetch: async (url, options) => {
    if (url === '/api/supervisor/start') {
      posts.push(JSON.parse(options.body));
      return refuse
        ? response({error: 'The read_only policy needs an existing target folder.'}, 400)
        : response({run_id: 'r2', deduplicated: false, status: 'queued'});
    }
    if (url === '/api/supervisor') return response({...RUNS, runs: []});
    return idleResponse(url);
  }});
  await tick();
  assert.match(ui.elements.get('runs-list').children[0].textContent, /No parallel runs yet/);
  ui.elements.get('run-objective').value = 'Summarize the project';
  ui.elements.get('run-target').value = '';
  ui.elements.get('run-policy').value = 'read_only';
  ui.elements.get('run-mode').value = 'plan';
  ui.elements.get('run-review').checked = true;
  ui.elements.get('run-hours').value = '2';
  await ui.run('startRun()');
  assert.match(ui.elements.get('run-message').textContent, /needs an existing target/);
  assert.equal(ui.elements.get('run-objective').value, 'Summarize the project');
  assert.equal(ui.elements.get('run-start').disabled, false);

  refuse = false;
  ui.elements.get('run-target').value = ' C:\\project ';
  await ui.run('startRun()');
  assert.deepEqual(posts.at(-1), {
    objective: 'Summarize the project', target: 'C:\\project', policy: 'read_only',
    mode: 'plan', review: true, hours: 2,
  });
  assert.equal(ui.elements.get('run-objective').value, '');
  assert.equal(ui.elements.get('run-message').textContent, 'Parallel run started.');

  ui.elements.get('run-objective').value = 'Another goal';
  ui.elements.get('run-hours').value = '100';
  await ui.run('startRun()');
  assert.match(ui.elements.get('run-message').textContent, /0.1 to 72/);
  ui.elements.get('run-objective').value = '   ';
  ui.elements.get('run-hours').value = '1';
  await ui.run('startRun()');
  assert.match(ui.elements.get('run-message').textContent, /Describe the objective/);
  assert.equal(posts.length, 2);
});

test('long histories have bounded DOM size and event text remains literal', async () => {
  const history = Array.from({length: 1200}, (_, index) => ({role:'assistant',text:'Entry ' + index}));
  history.at(-1).text = '<img src=x onerror=alert(1)>';
  const ui = environment({fetch: async url => url.startsWith('/api/task/')
    ? response({meta: {status:'running'}, events:history}) : idleResponse(url)});
  await tick();
  ui.run("selected='a'; selectionVersion++");
  await ui.run('renderSelectedTask()');
  const children = ui.elements.get('events').children;
  assert.equal(children.length, 501);
  assert.match(children[0].textContent, /latest 500/);
  assert.equal(children[1].textContent, 'Entry 700');
  assert.equal(children.at(-1).textContent, '<img src=x onerror=alert(1)>');
});
