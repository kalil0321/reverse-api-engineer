// Called by rae, over its connection to Chrome.
const LOOK = { title: "rae", color: "pink" };
let last = Promise.resolve();
let runs = 0;
const toUndo = new Set();

// A worker that another run has replaced still answers, but it can do nothing: any call to Chrome fails there.
const alive = () => chrome.tabGroups.query({}).then(() => true, () => false);
const arrive = async () => (await alive()) && ++runs;

// Chrome refuses to move tabs while the user drags one.
async function patiently(move) {
  for (let left = 5; ; left--) {
    try {
      return await move();
    } catch (error) {
      if (!left) throw error;
      await new Promise((again) => setTimeout(again, 200));
    }
  }
}

async function group(tab) {
  const [open] = await chrome.tabGroups.query({ ...LOOK, windowId: tab.windowId });
  const groupId = await patiently(() => chrome.tabs.group({ tabIds: [tab.id], ...(open && { groupId: open.id }) }));
  await chrome.tabGroups.update(groupId, LOOK);
  return groupId;
}

// Answers the group, or null for a tab left out of it. One at a time: two tabs opened together share one group.
function openInGroup(url) {
  const opening = last.then(async () => {
    const tab = await chrome.tabs.create({ url, active: false });
    return group(tab).catch(() => null);
  });
  last = opening.catch(() => {});
  return opening;
}

// Answers how many runs are left: the last one undoes the groups. A group its user has renamed is theirs.
async function leave(groupIds) {
  groupIds.forEach((id) => toUndo.add(id));
  if (--runs > 0) return runs;
  await last;
  for (const { id } of await chrome.tabGroups.query(LOOK)) {
    if (!toUndo.has(id)) continue;
    const tabs = await chrome.tabs.query({ groupId: id });
    await patiently(() => chrome.tabs.ungroup(tabs.map((tab) => tab.id))).catch(() => {});
  }
  return runs;
}
