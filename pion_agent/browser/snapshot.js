() => {
    const attribute = "data-pion-ref";
    const nodes = [];
    const lines = [];
    const maxLength = 20000;
    const maxRefs = 300;
    let length = 0;
    let truncated = false;

    // 清除隐藏元素和开放 shadow root 中的旧编号。
    const roots = [document];
    for (const root of roots) {
        for (const element of root.querySelectorAll("*")) {
            if (element.hasAttribute(attribute)) element.removeAttribute(attribute);
            if (element.shadowRoot) roots.push(element.shadowRoot);
        }
    }

    function addLine(line, minimum = 1) {
        const remaining = maxLength - length - (lines.length ? 1 : 0);
        if (remaining < minimum) {
            truncated = true;
            length = maxLength;
            return false;
        }
        if (line.length > remaining) {
            lines.push(line.slice(0, remaining).replace(/[\uD800-\uDBFF]$/, ""));
            truncated = true;
            length = maxLength;
            return true;
        }
        length += line.length + (lines.length ? 1 : 0);
        lines.push(line);
        return true;
    }

    const clean = (value) => value?.replace(/\s+/g, " ").trim() || "";
    const quote = (value) => JSON.stringify(value);
    const block = /^(address|article|blockquote|br|dd|details|div|dl|dt|fieldset|figcaption|figure|footer|form|h[1-6]|header|hr|li|main|nav|ol|p|pre|section|summary|table|td|th|tr|ul)$/;

    function kind(element) {
        const tag = element.localName;
        if (tag === "input") {
            if (["checkbox", "radio"].includes(element.type)) return element.type;
            if (["button", "image", "reset", "submit"].includes(element.type)) return "button";
            return element.type === "file" ? "file" : "textbox";
        }
        if (tag === "a" && element.hasAttribute("href")) return "link";
        if (tag === "textarea" || element.isContentEditable) return "textbox";
        if (tag === "button" || tag === "select") return tag;
        const role = clean(element.getAttribute("role"));
        if (role) return role.split(" ")[0];
        if (["onclick", "tabindex"].some((name) => element.hasAttribute(name))) return "button";
        return "";
    }

    function describe(element, role) {
        // 标签包住控件时，控件自身的文字（如下拉框的选项）不算进名字。
        const label = Array.from(element.labels || [], (item) => {
            const copy = item.cloneNode(true);
            copy.querySelectorAll("select, textarea, input, button").forEach((control) => control.remove());
            return clean(copy.textContent);
        }).join(" ");
        const name = [
            element.getAttribute("aria-label"), label, element.getAttribute("placeholder"),
            element.getAttribute("title"), element.innerText,
            role === "button" ? element.value : "",
        ].map(clean).find(Boolean) || "";
        let line = `[${nodes.length + 1}] ${role} ${quote(name.slice(0, 80))}`;
        if (role === "textbox") {
            const value = element.type === "password" ? "•••" : element.value ?? element.innerText ?? "";
            line += ` value=${quote(value.slice(0, maxLength + 1))}`;
        }
        if (element.localName === "select") {
            const chosen = Array.from(element.selectedOptions, (option) => option.label).join(" | ");
            const options = Array.from(element.options, (option) => clean(option.label)).join(" | ");
            line += ` value=${quote(chosen)} options: ${options}`;
        }
        if (element.checked || element.getAttribute("aria-checked") === "true") line += " checked";
        if (element.matches(":disabled") || element.getAttribute("aria-disabled") === "true") line += " disabled";
        return line;
    }

    addLine(`页面：${document.title}`);
    addLine(`网址：${location.href}`);
    let inline = "";
    function flush() {
        if (inline.trim()) addLine(inline.trim());
        inline = "";
    }

    const stack = document.body ? [[document.body, false]] : [];
    while (stack.length && length < maxLength) {
        const [node, suppressText] = stack.pop();
        if (node === null) {
            flush();
            continue;
        }
        if (node.nodeType === Node.TEXT_NODE) {
            const parent = node.parentElement;
            if (!suppressText && parent && getComputedStyle(parent).visibility === "visible") {
                inline = (inline + node.data.replace(/\s+/g, " ")).slice(0, maxLength + 1);
            }
            continue;
        }
        if (node.nodeType !== Node.ELEMENT_NODE) continue;
        const tag = node.localName;
        if (["script", "style", "noscript", "template"].includes(tag) || node.hidden) continue;
        const style = getComputedStyle(node);
        if (style.display === "none" || style.opacity === "0" || style.contentVisibility === "hidden") continue;
        const visible = style.visibility === "visible" && node.getClientRects().length > 0;
        if (tag === "iframe") {
            if (visible) {
                flush();
                addLine(`[iframe] ${node.src || "about:blank"}`);
            }
            continue;
        }

        const role = visible && kind(node);
        if (role) {
            flush();
            if (nodes.length === maxRefs) {
                truncated = true;
            } else if (addLine(describe(node, role), `[${nodes.length + 1}] ${role} `.length)) {
                nodes.push(node);
                node.setAttribute(attribute, String(nodes.length));
            }
        }
        if (block.test(tag) || !style.display.startsWith("inline")) {
            flush();
            stack.push([null, false]);
        }
        const assigned = tag === "slot" ? node.assignedNodes({flatten: true}) : [];
        const children = assigned.length ? assigned : (node.shadowRoot || node).childNodes;
        const namedControl = role && !["form", "group", "main", "navigation", "region"].includes(role);
        if (tag === "select" || tag === "textarea") continue;
        for (let i = children.length - 1; i >= 0; i--) {
            stack.push([children[i], suppressText || namedControl]);
        }
    }
    if (length < maxLength) flush();
    if (stack.length) truncated = true;
    return {url: location.href, title: document.title, text: lines.join("\n"), truncated, nodes};
}
