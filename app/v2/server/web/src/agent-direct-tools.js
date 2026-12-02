import { resourceId } from "./agent-resource-selection.js";

export function directToolDefaults(tools) {
  return tools.filter(tool => tool.default && !tool.defer_loading && tool.name !== "tool_expand_tools").map(tool => tool.name);
}

export function scopedToolChoices(items, tools, external) {
  const selected = new Set([...tools.map(name => resourceId("tools", name)), ...external.map(name => resourceId("external_tools", name))]);
  return items.filter(item => selected.has(item.id) && item.name !== "tool_expand_tools");
}

export function directToolChoices(scope) {
  return [...new Map(scope.map(item => [item.name, { ...item, id: resourceId("direct_tools", item.name), scope: "direct_tools" }])).values()];
}

export function updateDirectToolSelection(current, before, after) {
  const scope = new Set(after.map(item => item.name));
  const previous = new Set(before.map(item => item.name));
  return [...new Set([...current.filter(name => scope.has(name)),
    ...after.filter(item => item.available && !item.deferLoading && !previous.has(item.name)).map(item => item.name)])];
}
