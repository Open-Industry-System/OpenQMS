import {test,expect,type Page,type BrowserContext} from '@playwright/test';
const details=JSON.parse(process.env.AGENT_BROWSER_LOGIN!);
const colleague=JSON.parse(process.env.OUTCOME_APPROVER_LOGIN!);
const report=process.env.AGENT_BROWSER_REPORT!, task=process.env.AGENT_BROWSER_TASK!;
async function login(page:Page,context:BrowserContext,credentials:{username:string;password:string}){
  const origins=new Set([new URL(process.env.AGENT_BACKEND_URL!).origin,new URL(process.env.AGENT_BROWSER_URL!).origin]);
  await context.route('**/*',route=>{const url=route.request().url();return url.startsWith('data:') || origins.has(new URL(url).origin)?route.continue():route.abort();});
  await context.addInitScript(tenant=>{localStorage.setItem('tenant_slug',tenant);localStorage.setItem('openqms_locale','zh-CN');},process.env.AGENT_BROWSER_TENANT!);
  await page.goto('/login');await page.locator('#username').fill(credentials.username);await page.locator('#password').fill(credentials.password);
  await page.locator('button[type=submit]').click();await expect(page).toHaveURL(/dashboard/);
  await page.goto(`/capa/${report}`);
}
test('two roles collaborate on R5 proposals with immutable sidebar recipients',async({page,context,browser})=>{
  await login(page,context,details);
  await page.getByRole('button',{name:'Agent Task',exact:true}).click();
  await page.getByLabel('Select task',{exact:true}).selectOption(task);
  await expect(page.getByText('Current recipient:synthetic A · 1',{exact:true})).toBeVisible();
  await page.getByLabel('Select scope checkpoint',{exact:true}).selectOption(details.checkpoint);
  await expect(page.getByRole('region',{name:'Checkpoint partially withdrawn'})).toBeVisible();
  await page.getByRole('button',{name:'Close task sidebar',exact:true}).click();
  await page.getByRole('button',{name:'Create task from this report',exact:true}).click();
  await page.getByLabel('Plugin installation',{exact:true}).selectOption(details.installation);
  await page.getByLabel('New task model',{exact:true}).selectOption(details.model_b);
  await page.getByLabel('Append instruction',{exact:true}).fill('T8 Enter stays A');
  const append=page.waitForResponse(r=>r.url().endsWith(`/api/agent/tasks/${task}/messages`) && r.request().method()==='POST');
  await page.getByLabel('Append instruction',{exact:true}).press('Enter');expect((await append).status()).toBe(202);
  await expect(page.getByText('Current recipient:synthetic A · 1',{exact:true})).toBeVisible();
  await expect(page.getByRole('button',{name:'Add for synthetic A',exact:true})).toBeDisabled();
  await page.getByLabel('Initial instruction',{exact:true}).fill('T8 explicit new B');
  const created=page.waitForResponse(r=>new URL(r.url()).pathname==='/api/agent/tasks' && r.request().method()==='POST');
  await page.getByRole('button',{name:'Start new task with synthetic B · 1 (based on current root cause only)',exact:true}).click();
  const response=await created;expect(response.status()).toBe(201);expect(response.request().postDataJSON().initial_text).toBe('deliver_d4_root_cause_candidate_v1');const createdTask=await response.json();expect(createdTask.model_deployment.deployment_id).toBe(details.model_b);expect(createdTask.status).toBe('ready');
  await expect(page.getByText('Current recipient:synthetic B · 1',{exact:true})).toBeVisible();
  const finished=await page.request.post(`${process.env.AGENT_BACKEND_URL}/__t8_ui/complete`,{headers:{'X-Acceptance-Nonce':process.env.AGENT_HARNESS_NONCE!,'X-Tenant-ID':process.env.AGENT_BROWSER_TENANT!},data:{}});expect(finished.status(),await finished.text()).toBe(200);
  const second=await browser.newContext();const coworker=await second.newPage();
  try{
    await login(coworker,second,colleague);
    const panel=coworker.getByText('Agent D5 Suggestion',{exact:true});await expect(panel).toBeVisible();
    await expect(coworker.locator('p').filter({hasText:/^T8 Agent Original text$/})).toBeVisible();
    await coworker.getByLabel(`Final measure ${details.proposal}`,{exact:true}).fill('T8 Colleague confirms final measure');
    const adopted=coworker.waitForResponse(r=>r.url().endsWith(`/d5-proposals/${details.proposal}/adopt`));
    await coworker.getByRole('button',{name:`Adopt ${details.proposal}`,exact:true}).click();expect((await adopted).status()).toBe(200);
    await expect(coworker.getByText('Adopted',{exact:true})).toBeVisible();
    await expect(coworker.getByText('T8 Colleague confirms final measure',{exact:true})).toBeVisible();
    await expect(coworker.getByText(new RegExp(`Adopted by ${colleague.user_id}`))).toBeVisible();
    await coworker.reload();
    await expect(coworker.getByText('T8 Colleague confirms final measure',{exact:true})).toBeVisible();
    await expect(coworker.locator('p').filter({hasText:/^T8 Agent Original text$/})).toBeVisible();
    await page.getByRole('button',{name:'Close task sidebar',exact:true}).click();
    await page.getByRole('button',{name:'Refresh suggestions',exact:true}).click();
    await expect(page.getByText('Adopted',{exact:true})).toBeVisible();
    await expect(page.getByText('T8 Colleague confirms final measure',{exact:true})).toBeVisible();
    const revoked=await coworker.request.post(`${process.env.AGENT_BACKEND_URL}/__t8_ui/revoke-source`,{headers:{'X-Acceptance-Nonce':process.env.AGENT_HARNESS_NONCE!,'X-Tenant-ID':process.env.AGENT_BROWSER_TENANT!},data:{}});expect(revoked.status()).toBe(200);
    await coworker.getByRole('button',{name:'Refresh suggestions',exact:true}).click();
    await expect(coworker.getByText('T8 Colleague confirms final measure',{exact:true})).toHaveCount(0);
    await expect(coworker.locator('p').filter({hasText:/^T8 Agent Original text$/})).toHaveCount(0);
  }finally{await second.close();}
});
