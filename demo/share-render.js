/* Public snapshots are untrusted. Only render known fields with DOM text nodes;
 * Never insert arbitrary HTML or URLs; card faces use a strict Atlas allowlist. */
window.ShareRender = (() => {
  const array = value => Array.isArray(value) ? value : [];
  const record = value => value && typeof value === "object" && !Array.isArray(value);
  const rows = value => array(value).filter(record);
  const text = value => typeof value === "string" || typeof value === "number" ? String(value) : "";
  const join = (values, separator = " · ") => array(values).map(text).filter(Boolean).join(separator);

  function node(tag, className, value) {
    const element = document.createElement(tag);
    if (className) element.className = className;
    if (value != null) element.textContent = text(value);
    return element;
  }

  function renderTokens(tokens, parent) {
    const tags = { paragraph: "p", strong: "strong", em: "em", del: "del", blockquote: "blockquote" };
    for (const token of tokens) {
      if (Object.hasOwn(tags, token.type)) {
        const child = node(tags[token.type]);
        renderTokens(token.tokens, child);
        parent.append(child);
      } else if (token.type === "heading") {
        const heading = node(`h${Math.min(6, token.depth + 2)}`);
        renderTokens(token.tokens, heading);
        parent.append(heading);
      } else if (token.type === "code") {
        const pre = node("pre");
        pre.append(node("code", null, token.text));
        parent.append(pre);
      } else if (token.type === "list") {
        const list = node(token.ordered ? "ol" : "ul");
        if (token.ordered) list.start = token.start;
        for (const item of token.items) {
          const li = node("li");
          if (item.task) li.append(item.checked ? "☑ " : "☐ ");
          renderTokens(item.tokens, li);
          list.append(li);
        }
        parent.append(list);
      } else if (token.type === "table") {
        const frame = node("div", "share-table");
        const table = node("table");
        const head = table.createTHead();
        const body = table.createTBody();
        for (const [index, row] of [token.header, ...token.rows].entries()) {
          const tr = (index === 0 ? head : body).insertRow();
          for (const field of row) {
            const cell = node(index === 0 ? "th" : "td");
            if (index === 0) cell.scope = "col";
            renderTokens(field.tokens, cell);
            tr.append(cell);
          }
        }
        frame.append(table);
        parent.append(frame);
      } else if (token.type === "codespan") {
        parent.append(node("code", null, token.text));
      } else if (token.type === "br" || token.type === "hr") {
        parent.append(node(token.type));
      } else if (token.type === "link") {
        // The destination is copied as text, never used as a URL or fetched.
        renderTokens(token.tokens, parent);
        if (token.text !== token.href) parent.append(`（${token.href}）`);
      } else if (token.tokens) {
        renderTokens(token.tokens, parent);
      } else if (token.type !== "space" && token.type !== "def") {
        parent.append(text(token.text ?? token.raw));
      }
    }
  }

  function markdown(value) {
    const content = node("div", "share-markdown");
    try {
      // Lex only: Marked's HTML output is not safe for public snapshots.
      renderTokens(marked.lexer(value, { gfm: true }), content);
    } catch {
      content.classList.add("share-plain");
      content.textContent = value;
    }
    return content;
  }

  function paragraph(parent, value, className = "share-meta") {
    if (text(value)) parent.append(node("p", className, value));
  }

  function list(parent, values, ordered = false) {
    const items = array(values).map(text).filter(Boolean);
    if (!items.length) return;
    const element = node(ordered ? "ol" : "ul");
    element.append(...items.map(value => node("li", null, value)));
    parent.append(element);
  }

  function section(parent, label, body) {
    if (!body.childNodes.length) return;
    parent.append(node("h4", null, label), body);
  }

  function disclosure(parent, label, body, open = false) {
    if (!body.childNodes.length) return;
    const details = node("details", "share-disclosure");
    details.open = open;
    details.append(node("summary", null, label), body);
    parent.append(details);
  }

  function teamCard(team, index, parent) {
    const members = rows(team["编队"]);
    const names = members.filter(member => text(member["位置"]).startsWith("前排")).map(member => member["从者"]);
    const bond = team["单场羁绊"];
    const total = typeof bond?.["合计"] === "number" ? `单场羁绊 ${bond["合计"].toLocaleString("zh-CN")}` : "";
    const body = node("div", "share-card");
    paragraph(body, join([team["来源"], team["队伍来源区服"]]));
    const evidence = node("div");
    list(evidence, team["匹配依据"]);
    section(body, "匹配依据", evidence);
    for (const note of array(team["国服尚未实装"])) {
      if (text(note)) paragraph(body, `国服尚未实装 · ${note}`);
    }
    if (members.length) {
      const roster = node("ul", "share-roster");
      for (const member of members) {
        const entry = node("li");
        entry.append(node("strong", null, join([member["位置"], member["从者"], member["来源"]])));
        paragraph(entry, member["练度"]);
        paragraph(entry, join([member["礼装"], ...array(member["冠位礼装"])], " ／ "));
        if (text(member["附加技能"])) paragraph(entry, `附加技能 ${member["附加技能"]}`);
        roster.append(entry);
      }
      section(body, "编队", roster);
    }
    if (text(team["魔术礼装"])) paragraph(body, `魔术礼装 · ${team["魔术礼装"]}`);
    const turns = node("div");
    for (const turn of rows(team["回合"])) {
      paragraph(turns, text(turn["回合"]) ? `第 ${turn["回合"]} 回合` : "");
      list(turns, turn["操作"], true);
    }
    section(body, "逐回合操作", turns);
    const np = node("div", "share-card");
    list(np, rows(team["首回合出卡前NP"]).map(row => join([row["从者"], row["NP"], row["本回合宝具"]])));
    disclosure(body, "首回合出卡前 NP", np);
    const breakdown = node("div", "share-card");
    list(breakdown, rows(bond?.["成员"]).map(row => join([row["从者"], row["单场羁绊"]])));
    paragraph(breakdown, bond?.["说明"]);
    disclosure(body, "羁绊明细", breakdown);
    list(body, team["说明"]);
    disclosure(parent, join([`队伍 ${index + 1}`, join(names, "、"), total]), body, index === 0);
  }

  function profileHeader(card, row, meta) {
    const header = node("div", "share-profile-header");
    const avatar = row["头像"];
    if (typeof avatar === "string" && /^https:\/\/static\.atlasacademy\.io\/(CN|JP)\/Faces\/f_[0-9]{1,20}\.png$/.test(avatar)) {
      const image = node("img", "share-face");
      image.alt = "";
      image.width = image.height = 48;
      image.loading = "lazy";
      image.referrerPolicy = "no-referrer";
      image.addEventListener("error", () => image.remove(), { once: true });
      image.src = avatar;
      header.append(image);
    }
    const labels = node("div", "share-profile-labels");
    labels.append(node("h3", null, row["名称"]));
    paragraph(labels, meta);
    header.append(labels);
    if (text(row["数值"])) header.append(node("strong", "share-card-value", row["数值"]));
    card.append(header);
  }

  function effectList(parent, effects) {
    const entries = rows(effects);
    if (!entries.length) return;
    const ul = node("ul", "share-effects");
    for (const effect of entries) {
      const li = node("li");
      li.append(node("strong", null, effect["效果"]));
      if (text(effect["数值"])) li.append(" ", node("strong", "share-card-value", effect["数值"]));
      paragraph(li, join([effect["对象"], effect["条件"], effect["成长"], effect["持续"],
        effect["次数"], effect["限定"], effect["触发"]]));
      ul.append(li);
    }
    parent.append(ul);
  }

  function servantCard(row, compare) {
    const card = node("section", "share-card share-profile");
    profileHeader(card, row, join([
      row["基础"]?.["职阶"] ?? row["职阶"], row["基础"]?.["稀有度"] ?? row["稀有度"],
      text(row["宝具"]) || join(row["命中的宝具"], " ／ "),
    ]));
    list(card, row["依据"]);
    for (const group of ["技能", "宝具", "职阶技能", "附加技能"]) {
      const details = node("div", "share-card");
      for (const entry of rows(row[group])) {
        const label = compare && group === "技能" ? `技能${text(entry["槽位"])}` : "";
        details.append(node("h4", null, join([label, entry["名称"]])));
        paragraph(details, join([entry["卡色"], entry["范围"], entry["冷却"]]));
        effectList(details, entry["效果"]);
      }
      if (compare) section(card, group, details);
      else disclosure(card, group, details);
    }
    paragraph(card, row["数据说明"]);
    return card;
  }

  function craftEssenceCard(row) {
    const card = node('article', 'share-card share-profile');
    const base = row['基础'];
    profileHeader(card, row, join([base?.['稀有度'] || row['稀有度'],
      base?.['满级ATK'] != null ? `ATK ${text(base['满级ATK'])}` : '',
      base?.['满级HP'] != null ? `HP ${text(base['满级HP'])}` : '']));
    list(card, row['依据']);
    for (const effect of rows(row['礼装效果'])) {
      const body = node('div');
      effectList(body, effect['效果']);
      section(card, join([effect['名称'], effect['版本']]) || '礼装效果', body);
    }
    return card;
  }

  function renderDisplay(data) {
    const cards = node("div", "share-results");
    if (!record(data)) return cards;
    const type = data["类型"];
    if (type === "共享队伍") {
      const quest = data["关卡"];
      if (text(quest?.["名称"])) cards.append(node("h3", null, quest["名称"]));
      paragraph(cards, join([data["数据说明"], quest?.["敌人数据"]]));
      paragraph(cards, data["结论"], "share-summary");
      rows(data["推荐编队"]).forEach((team, index) => teamCard(team, index, cards));
      list(cards, data["说明"]);
    } else if (["从者", "从者列表", "从者对比", "礼装", "礼装列表", "礼装对比"].includes(type)) {
      const entries = rows(data["项目"]);
      const compare = type.endsWith('对比');
      const isCe = type.startsWith('礼装');
      const render = isCe ? craftEssenceCard : servantCard;
      if (!entries.length) return cards;
      const count = data["总数"];
      if (Number.isInteger(count)) {
        paragraph(cards, `符合条件共 ${count} ${isCe ? '张' : '位'}${entries.length < count ? `，本次列出 ${entries.length} ${isCe ? '张' : '位'}` : ""}`);
      }
      paragraph(cards, data["条件"]);
      const grid = node("div", compare ? "share-compare" : "share-profiles");
      grid.append(...(compare ? entries : entries.slice(0, 6)).map(row => render(row, compare)));
      cards.append(grid);
      if (!compare && entries.length > 6) {
        const more = node("div", "share-card share-profiles");
        more.append(...entries.slice(6).map(row => render(row, false)));
        disclosure(cards, "查看更多", more);
      }
    }
    return cards;
  }

  function validMessages(messages) {
    return Array.isArray(messages) && messages.length > 0 && Array.from(messages).every(message => (
      record(message) && (message.role === "user" || message.role === "assistant") && typeof message.text === "string"
    ));
  }

  function renderMessages(messages) {
    const transcript = document.createDocumentFragment();
    for (const { role, text: content, display } of messages) {
      const isQuestion = role === "user";
      const message = node("article", isQuestion ? "share-question" : "share-answer");
      message.setAttribute("aria-label", isQuestion ? "提问" : "Laplace 回答");
      if (isQuestion) message.textContent = content;
      else {
        const cards = renderDisplay(display);
        if (cards.childNodes.length) message.append(cards);
        if (content) message.append(markdown(content));
      }
      transcript.append(message);
    }
    return transcript;
  }

  return Object.freeze({ validMessages, renderMessages });
})();
