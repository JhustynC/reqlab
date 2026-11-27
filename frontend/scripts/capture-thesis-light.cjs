// Captures the actual Angular UI with an isolated, synthetic fixture, never against a live API.
// Usage: node scripts/capture-thesis-light.cjs <angular browser build> <output directory>
const assert = require('node:assert/strict');
const { createServer } = require('node:http');
const fs = require('node:fs/promises');
const path = require('node:path');
const { chromium } = require('playwright');

const build = path.resolve(process.argv[2]);
const out = path.resolve(process.argv[3]);
const projectId = 'demo-tesis';
const stamp = '2026-11-26T12:00:00Z';
const project = { id: projectId, name: 'Mesa de ayuda', description: 'Proyecto sintético de demostración', domain: 'Soporte interno', status: 'review', definition_confirmed: 1, archived_at: null, created_at: stamp, updated_at: stamp, source_count: 3, fragment_count: 3, artifact_count: 3 };
const sources = [
  ['recepcion.txt', 'note'],
  ['entrevista.txt', 'interview'],
  ['reglas.md', 'document'],
].map(([original_name, source_kind], i) => ({ id: 's'+i, project_id: projectId, source_code: 'SRC-00'+(i+1), original_name, content_type: 'text/plain', source_kind, status: 'indexed', created_at: stamp }));
const text = 'Al registrar una solicitud, el sistema debe asignarle un identificador único y conservar el estado y el responsable que le dé seguimiento.';
const fragment = { fragment_key: 'SRC-001-F001', heading: 'Recepción de solicitudes', position: 1, source_code: 'SRC-001', source_name: sources[0].original_name, text, metadata: {} };
const questions = [
  { id: 'q1', question_key: 'objective', question: 'Objetivo principal del sistema', rationale: 'Describe el resultado que se espera obtener con el producto.', origin: 'core', dimension: 'objective', answer: 'Centralizar la atención de solicitudes.', suggested_answer: 'Centralizar la atención de solicitudes.' },
  { id: 'q2', question_key: 'scope', question: '¿Quién podrá consultar las solicitudes?', rationale: 'La entrevista no define qué información podrá ver cada participante.', origin: 'dynamic', dimension: 'scope', answer: 'La mesa de ayuda y la persona responsable del caso.', suggested_answer: '' },
].map(row => ({ ...row, project_id: projectId, required: 1, evidence: [fragment.fragment_key], confidence: 'high' }));
const artifacts = [
  ['RF', 'Registro de solicitudes', 'Cuando se registre una solicitud, el sistema deberá asignarle un identificador único.'],
  ['RNF', 'Disponibilidad del registro', 'El registro deberá estar disponible durante la jornada de atención.'],
  ['HU', 'Seguimiento de una solicitud', 'Como operadora, quiero consultar el estado y el responsable de una solicitud para dar seguimiento al caso.'],
].map(([artifact_type, title, description], i) => ({
  id: 'a'+i, project_id: projectId, artifact_key: artifact_type+'-001', artifact_type, title, description,
  priority: 'No definida', priority_source: 'no_definida', source_fragments: [i===1 ? 'SRC-003-F001' : fragment.fragment_key],
  related_artifacts: i===2 ? ['RF-001'] : [], status: 'propuesto', version: 1, created_at: stamp, updated_at: stamp,
  acceptance_criteria: i===2 ? ['El estado y la persona responsable son visibles en la ficha.'] : [],
  verification_criteria: ['Comprobar la condición descrita con una solicitud de prueba.'],
  ears_pattern: i===0 ? 'Basado en evento' : 'No aplica', rationale: '', validation: {},
}));
const counts = { RF: 1, RNF: 1, HU: 1 };
const limits = { RF: 2, RNF: 2, HU: 2 };
const run = { id: 'run-demo', project_id: projectId, phase: 'generation', status: 'completed', agent_id: 'demo', parameters: { progress: 100, generation_limits: limits, metrics: { generated_counts: counts, generation_limits: limits, completed_types: ['RF','RNF','HU'] } } };
const token = { total_tokens: 0, by_phase: {}, unreported_runs: 0, scope: 'demo' };
const types = { '.js':'text/javascript', '.css':'text/css', '.html':'text/html', '.svg':'image/svg+xml', '.png':'image/png', '.ico':'image/x-icon' };
const server = createServer(async (req, res) => {
  const pathname = new URL(req.url, 'http://localhost').pathname;
  const leaf = path.basename(pathname);
  if (pathname.startsWith('/api/')) { res.writeHead(500).end(); return; }
  const target = path.join(build, path.extname(leaf) ? leaf : 'index.html');
  try { res.writeHead(200, { 'Content-Type': types[path.extname(target)] || 'application/octet-stream' }).end(await fs.readFile(target)); }
  catch { res.statusCode=404; res.end(); }
});

async function capture() {
  await fs.mkdir(out, { recursive: true });
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  const address = 'http://127.0.0.1:'+server.address().port;
  let browser;
  try {
    browser = await chromium.launch({ channel: 'msedge', headless: true });
    const page = await browser.newPage({ viewport: { width: 1200, height: 920 }, deviceScaleFactor: 2, reducedMotion: 'reduce' });
    const requests = [];
    const errors = [];
    page.on('pageerror', error => errors.push(error.message));
    await page.route('**/api/**', route => {
      const request = route.request();
      assert.equal(request.method(), 'GET');
      const key = new URL(request.url()).pathname.split('/').slice(4).join('/');
      const json = ({
        '': project, sources, 'definition/questions': questions, artifacts,
        validation: { report:null, created_at:null }, 'token-usage': token,
        'runs/latest': { run }, 'definition/run/latest': { run:null },
        'generation/recommendations': { limits:{}, inputs:{}, formula:'', interpretation:'' },
        'fragments/SRC-001-F001': fragment,
        'artifacts/a0/versions': [],
      })[key];
      if (json === undefined) { requests.push(key); return route.fulfill({ status:404, json:{} }); }
      return route.fulfill({ json });
    });
    const go = async (phase, suffix='') => {
      await page.goto(address + '/projects/'+projectId+'/'+phase+suffix);
      await page.locator('.workspace').waitFor();
      await page.evaluate(() => document.fonts.ready);
      assert.equal(await page.locator('html').getAttribute('data-theme'), 'light');
    };
    const snap = (selector, filename) => page.locator(selector).first().screenshot({path:path.join(out,filename+'.png'),animations:'disabled'});
    const contrast = async (selector) => {
      const ratio = await page.locator(selector).first().evaluate(el => {
        const rgb = value => value.match(/\d+(?:\.\d+)?/g).map(Number);
        const lum = color => rgb(color).slice(0,3).reduce((sum,c,i) => {
          const s = c/255;
          return sum+[.2126,.7152,.0722][i]*(s<=.04045 ? s/12.92 : ((s+.055)/1.055)**2.4);
        },0);
        let bg, node = el;
        while (node) {
          const color = getComputedStyle(node).backgroundColor;
          if (color !== 'transparent' && (rgb(color).length === 3 || rgb(color)[3] === 1)) { bg=color; break; }
          node = node.parentElement;
        }
        const a=lum(getComputedStyle(el).color), b=lum(bg);
        return (Math.max(a,b)+.05)/(Math.min(a,b)+.05);
      });
      assert.ok(ratio>=4.5, selector+' contrast '+ratio.toFixed(2)+':1');
      console.log(selector+' '+ratio.toFixed(2)+':1');
    };
    await go('sources');
    const sourcePanel = await page.locator('.main-panel').boundingBox();
    const sourceActions = await page.locator('.main-panel .stage-footer').boundingBox();
    await page.screenshot({
      path:path.join(out,'reqlab-fuentes.png'),
      clip:{x:sourcePanel.x,y:sourcePanel.y,width:sourcePanel.width,height:sourceActions.y+sourceActions.height+22-sourcePanel.y},
      animations:'disabled'
    });
    await go('definition');
    await contrast('.provisional-card textarea');
    await snap('.provisional-card', 'reqlab-definicion-formulario');
    await snap('.sticky-actions', 'reqlab-definicion-confirmada');
    await go('generation');
    await contrast('.generation-summary-grid small');
    await snap('.generation-summary', 'reqlab-generacion');
    await go('review', '?tab=trace');
    await page.getByRole('button', {name:'RF-001', exact:true}).first().waitFor();
    const surfaces = await page.locator('.sources-panel, .main-panel, .results-panel').evaluateAll(panels => panels.map(el=>getComputedStyle(el).backgroundColor));
    assert.equal(new Set(surfaces).size,3);
    await contrast('.result-tile.lilac strong');
    await contrast('.result-tile.mint strong');
    await contrast('.result-tile.sand strong');
    await contrast('.result-tile.blue strong');
    await contrast('.review-stage .table-wrap th');
    await page.screenshot({path:path.join(out,'reqlab-interfaz-completa.png'), animations:'disabled'});
    await page.locator('.review-stage .table-wrap').first().screenshot({
      path:path.join(out,'reqlab-trazabilidad.png'),
      style:'.review-stage .table-wrap tbody tr:not(:first-child), .review-stage .table-wrap th:nth-child(n+3), .review-stage .table-wrap td:nth-child(n+3){display:none} .review-stage .table-wrap{max-width:420px}',
      animations:'disabled'
    });
    await page.locator('.review-stage .table-wrap').getByRole('button', {name:'SRC-001-F001', exact:true}).first().click();
    await page.getByText('Evidencia de origen', {exact:true}).waitFor();
    await contrast('.results-panel .evidence');
    const detail = page.getByText('Evidencia de origen', {exact:true}).first();
    await detail.scrollIntoViewIfNeeded();
    const panel = await page.locator('.results-panel').first().boundingBox();
    const last = await page.locator('.results-panel .evidence').first().boundingBox();
    await page.screenshot({
      path:path.join(out,'reqlab-fragmento.png'),
      clip:{x:panel.x,y:panel.y,width:panel.width,height:last.y+last.height+16-panel.y},
      animations:'disabled',
    });
    await go('export');
    await contrast('.export-stage .notice');
    await contrast('.export-stage .btn.primary');
    const warning = await page.locator('.export-stage .notice').first().boundingBox();
    const summary = await page.locator('.export-stage .summary-list').first().boundingBox();
    await page.screenshot({
      path:path.join(out,'reqlab-exportacion.png'),
      clip:{x:warning.x-8,y:warning.y-8,width:warning.width+16,height:summary.y+summary.height-warning.y+16},
      animations:'disabled',
    });
    await page.getByRole('button',{name:'Tema oscuro'}).click();
    assert.equal(await page.locator('html').getAttribute('data-theme'), 'dark');
    await page.reload();
    assert.equal(await page.locator('html').getAttribute('data-theme'), 'dark');
    await page.getByRole('button',{name:'Tema claro'}).click();
    assert.deepEqual(errors, []);
    assert.deepEqual(requests, []);
    console.log('Capturas en tema claro y persistencia del selector verificadas.');
  } finally {
    await browser?.close();
    server.close();
  }
}
capture().catch(error => { console.error(error); process.exitCode = 1; });
