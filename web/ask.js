const $=selector=>document.querySelector(selector);
const state={askSerial:0,asking:false,clarificationContext:null};
const numberFormat=new Intl.NumberFormat('zh-CN');
function element(tag,className,text){const n=document.createElement(tag);if(className)n.className=className;if(text!==undefined&&text!==null)n.textContent=String(text);return n;}
function displayValue(value,fallback='未提供'){if(value===undefined||value===null||value==='')return fallback;if(Array.isArray(value))return value.map(v=>typeof v==='object'?JSON.stringify(v):String(v)).join(' · ');return typeof value==='object'?JSON.stringify(value):String(value);}
async function api(path,options={},timeout=30000){const controller=new AbortController(),timer=setTimeout(()=>controller.abort(),timeout);try{const response=await fetch(path,{...options,signal:controller.signal,headers:{Accept:'application/json',...options.headers}});const data=await response.json();if(!response.ok)throw new Error(typeof data.detail==='string'?data.detail:'查询未完成。');return data;}finally{clearTimeout(timer);}}
function setQuestion(question, focus = false) {
    state.clarificationContext = null;
    $("#question-input").value = question;
    if (focus) {
        $("#assistant").scrollIntoView({ behavior: "smooth", block: "start" });
        $("#question-input").focus({ preventScroll: true });
    }
}

function setTab(tab) {
    document.querySelectorAll(".answer-tab").forEach((button) => {
        const selected = button.dataset.tab === tab;
        button.classList.toggle("selected", selected);
        button.setAttribute("aria-selected", String(selected));
        button.tabIndex = selected ? 0 : -1;
    });
    $("#evidence-content").hidden = tab !== "evidence";
    $("#trace-content").hidden = tab !== "trace";
}

function appendAnswerWithCitations(container, answer, citations) {
    // Only known citation markers become links. All response content remains text.
    const knownIds = new Map();
    citations.forEach((citation, index) => {
        knownIds.set(String(citation.id), index);
        knownIds.set(String(index + 1), index);
    });
    const text = String(answer || "本次未生成回答。");
    const pattern = /\[([^\[\]\n]{1,5000})\]/g;
    let cursor = 0;
    for (const match of text.matchAll(pattern)) {
        const index = knownIds.get(match[1]);
        if (index === undefined) continue;
        container.append(document.createTextNode(text.slice(cursor, match.index)));
        const link = element("a", "", `[${index + 1}]`);
        link.href = `#citation-${index + 1}`;
        link.title = citations[index].title || "查看引用证据";
        link.addEventListener("click", () => {
            setTab("evidence");
            const card = document.getElementById(`citation-${index + 1}`);
            if (card) card.open = true;
        });
        container.append(link);
        cursor = match.index + match[0].length;
    }
    container.append(document.createTextNode(text.slice(cursor)));
}

function safeSourceLink(value) {
    if (typeof value !== "string") return null;
    try {
        const url = new URL(value);
        return ["https:", "http:"].includes(url.protocol) ? url.href : null;
    } catch { return null; }
}

function citationFields(citation) {
    const fields = element("dl", "citation-fields");
    const rows = [["证据 ID", citation.id], ["数据来源", citation.source], ["实体标识", citation.entity_id], ["来源定位", citation.source_locator]];
    if (citation.identity_level) rows.push(["身份匹配", `${citation.identity_level}（不等于疗效证据）`]);
    rows.forEach(([label, value]) => {
        if (value === undefined || value === null || value === "") return;
        fields.append(element("dt", "", label));
        const dd = element("dd");
        const linkValue = safeSourceLink(value);
        if (linkValue) {
            const link = element("a", "", value);
            link.href = linkValue;
            link.target = "_blank";
            link.rel = "noreferrer noopener";
            dd.append(link);
        } else dd.textContent = displayValue(value);
        fields.append(dd);
    });
    return fields;
}

function renderCitations(citations) {
    const container = $("#evidence-content");
    container.replaceChildren();
    $("#citation-count").textContent = String(citations.length);
    if (!citations.length) { container.append(element("p", "no-evidence", "本次没有可引用的证据记录。")); return; }
    const grid = element("div", "evidence-grid");
    citations.forEach((citation, index) => {
        const card = element("details", "evidence-card");
        card.id = `citation-${index + 1}`;
        card.open = citations.length <= 2;
        const summary = element("summary");
        summary.append(element("span", "citation-index", String(index + 1).padStart(2, "0")), element("span", "citation-title", citation.title || citation.entity_id || citation.id || "证据记录"), element("span", "citation-toggle", "+"));
        card.append(summary);
        if (citation.text) card.append(element("div", "citation-snippet", citation.text));
        card.append(citationFields(citation));
        const verify=element('button','','回读引用');verify.type='button';
        verify.addEventListener('click',async()=>{try{const reread=await api('/api/evidence/'+encodeURIComponent(citation.id));verify.textContent=reread.text===citation.text?'已按原版本核对':'内容不一致';}catch(e){verify.textContent=e.message;}});
        card.append(verify);
        grid.append(card);
    });
    container.append(grid);
}

const toolLabels = { "resolve_entity": "识别药材实体", "search_herbs": "检索药材", "herb_compounds": "查询关联成分", "get_compounds": "查询关联成分", "get_targets": "查询靶点来源", "common_compounds": "查找共同成分", "compare_herbs": "比较共同成分", "search_evidence": "检索证据", "retrieve": "检索证据", "retrieve_documents": "检索证据", "generate": "组织回答", "generation_guard": "核对回答格式与引用", "validate": "核对来源", "policy": "检查问题范围", "route": "识别问题类型", "answer": "生成回答", "llm": "模型辅助组织回答", "safety": "检查问题范围" };

function renderTrace(trace) {
    $("#trace-count").textContent = String(trace.length);
    const container = $("#trace-content");
    container.replaceChildren();
    if (!trace.length) { container.append(element("p", "no-evidence", "本次没有可展示的执行记录。")); return; }
    const list = element("ol", "trace-list");
    trace.forEach((step, index) => {
        const li = element("li", "trace-step");
        li.append(element("span", "trace-step-index", String(index + 1)));
        const body = element("div");
        const rawName = step.tool || step.step || "执行步骤";
        const name = toolLabels[rawName] || displayValue(rawName);
        body.append(element("div", "trace-step-name", name));
        body.append(element("div", "trace-step-detail", displayValue(step.detail, statusLabels[step.status] || step.status || "已完成")));
        li.append(body);
        if (typeof step.elapsed_ms === "number") li.append(element("span", "trace-time", `${numberFormat.format(Math.round(step.elapsed_ms))} ms`));
        list.append(li);
    });
    container.append(list);
}

const statusLabels = { completed: "检索完成", refused: "已保留边界", needs_clarification: "需要补充信息", success: "已完成", ok: "已完成", skipped: "已跳过", error: "未完成" };

function renderAnswer(data, question) {
    const citations = Array.isArray(data.citations) ? data.citations : [];
    const trace = Array.isArray(data.trace) ? data.trace : [];
    $("#answer-badge").textContent = statusLabels[data.status] || "回答已返回";
    $("#answer-question").textContent = question;
    const body = element("div", "answer-text");
    appendAnswerWithCitations(body, data.answer, citations);
    $("#answer-content").replaceChildren(body);
    if (data.status === "needs_clarification" && Array.isArray(data.candidates)) {
        const options = element("div", "answer-candidates");
        options.setAttribute("aria-label", "候选实体");
        for (const row of data.candidates) {
            const item = row.item || row;
            if (!/^[HCT]\d{7}$/.test(item.id)) continue;
            const choice = element("button", "button secondary", `${item.name || item.gene_symbol || item.id} · ${item.id}`);
            choice.type = "button";
            choice.addEventListener("click", () => {
                const term = data.clarification_query;
                const revised = term && question.includes(term) ? question.replaceAll(term, item.id) : `${question}（${item.id}）`;
                setQuestion(revised, true);
                state.clarificationContext = data.read_context || null;
            });
            options.append(choice);
        }
        if (options.children.length) $("#answer-content").append(options);
    }
    const meta = $("#answer-meta");
    meta.replaceChildren();
    meta.append(element("span", "", data.engine === "langgraph" ? "模型辅助回答" : "本地证据检索"));
    if (typeof data.timing_ms === "number") meta.append(element("span", "", `耗时 ${numberFormat.format(Math.round(data.timing_ms))} ms`));
    if (data.run_id) meta.append(element("span", "", `记录 ${data.run_id}`));
    renderCitations(citations);
    renderTrace(trace);
    const limitations = Array.isArray(data.limitations) ? data.limitations : data.limitations ? [data.limitations] : [];
    const boundary = $("#answer-limitations");
    boundary.replaceChildren();
    boundary.hidden = !limitations.length;
    if (limitations.length) {
        boundary.append(element("strong", "", "阅读这份回答时，请留意"));
        const list = element("ul");
        limitations.forEach((item) => list.append(element("li", "", displayValue(item))));
        boundary.append(list);
    }
    setTab("evidence");
}

async function askQuestion(question) {
    const q = question.trim();
    if (!q || state.asking) return;
    const serial = ++state.askSerial;
    state.asking = true;
    $("#ask-button").disabled = true;
    $("#ask-button").textContent = "正在查询…";
    $("#answer-panel").hidden = false;
    $("#answer-badge").textContent = "查询中";
    $("#answer-question").textContent = q;
    $("#answer-content").replaceChildren();
    $("#answer-meta").replaceChildren();
    $("#answer-limitations").hidden = true;
    $("#answer-loading").hidden = false;
    $("#evidence-content").replaceChildren();
    $("#trace-content").replaceChildren();
    $("#citation-count").textContent = "0";
    $("#trace-count").textContent = "0";
    $("#answer-panel").setAttribute("aria-busy", "true");
    setTab("evidence");
    $("#answer-panel").scrollIntoView({ behavior: "smooth", block: "start" });
    try {
        const versions = new URLSearchParams(Object.entries(state.clarificationContext || {}).filter(([,value]) => typeof value === "string"));
        const data = await api(`/api/research${versions.size ? `?${versions}` : ""}`, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ question: q, mode: $("#mode-select").value, top_k: 6 }) }, 90000);
        if (serial !== state.askSerial) return;
        renderAnswer(data, q);
    } catch (error) {
        if (serial !== state.askSerial) return;
        $("#answer-badge").textContent = "查询未完成";
        $("#answer-content").replaceChildren(element("div", "error-message", error.name === "AbortError" ? "本次查询等待较久，请稍后重试。若使用模型辅助，请检查模型连接配置。" : error.message));
    } finally {
        if (serial === state.askSerial) {
            state.asking = false;
            $("#ask-button").disabled = false;
            $("#ask-button").replaceChildren(document.createTextNode("检索并回答 "), element("span", "", "↑"));
            $("#answer-loading").hidden = true;
            $("#answer-panel").removeAttribute("aria-busy");
        }
    }
}

document.querySelectorAll("[data-question]").forEach((button) => button.addEventListener("click", () => setQuestion(button.dataset.question, true)));
$("#ask-form").addEventListener("submit", (event) => { event.preventDefault(); askQuestion($("#question-input").value); });
$("#question-input").addEventListener("keydown", (event) => { if (event.key === "Enter" && (event.ctrlKey || event.metaKey)) { event.preventDefault(); $("#ask-form").requestSubmit(); } });
document.querySelectorAll("[data-tab]").forEach((button) => {
    button.addEventListener("click", () => setTab(button.dataset.tab));
    button.addEventListener("keydown", (event) => {
        if (["ArrowLeft", "ArrowRight", "Home", "End"].includes(event.key)) {
            event.preventDefault();
            const target = event.key === "Home" ? "evidence" : event.key === "End" ? "trace" : button.dataset.tab === "evidence" ? "trace" : "evidence";
            setTab(target);
            $(`#tab-${target}`).focus();
        }
    });
});

async function initialize(){try{const data=await api('/api/stats');const synthetic=data.snapshot?.data_kind==='synthetic';$('#demo-scope-note').textContent=synthetic?'当前为合成演示，全部关系为构造数据。':data.backend==='sqlite-baseline'?'当前为显式历史 SQLite 子集模式。':'当前问答查询已发布 Neo4j 图，每次回答固定数据版本。';const option=$('#mode-select option[value="llm"]');option.disabled=!data.capabilities?.research_llm;option.textContent=data.capabilities?.research_llm?'模型辅助回答':'模型辅助 · 未配置';$('#footer-version').textContent=data.version||data.snapshot?.id||'已连接数据服务';}catch(e){$('#demo-scope-note').textContent='数据服务未连接，请检查本地服务。';$('#demo-scope-note').title=e.message;}const q=new URLSearchParams(location.search).get('q');if(q)$('#question-input').value=q.slice(0,1000);}
setTab('evidence');initialize();
