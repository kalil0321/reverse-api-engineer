// Called by rae, over its connection to Chrome.
const LOOK = { title: "rae", color: "pink" };
const mine = new Set();
let last = Promise.resolve();
let runs = 0;

// A worker that another run has replaced still answers, but it can do nothing: any call to Chrome fails there.
const alive = () => chrome.tabGroups.query({}).then(() => true, () => false);
const arrive = async () => (await alive()) && ++runs;

// Chrome puts what a grouped tab opens in its group.
chrome.tabs.onCreated.addListener((tab) => {
  if (mine.has(tab.openerTabId)) mine.add(tab.id);
});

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
}

// Answers the tab, in the group unless Chrome refused. One at a time: two tabs opened together share one group.
function openInGroup(url) {
  const opening = last.then(async () => {
    const tab = await chrome.tabs.create({ url, active: false });
    mine.add(tab.id);
    await group(tab).catch(() => {});
    return tab.id;
  });
  last = opening.catch(() => {});
  return opening;
}

// Answers how many runs are left: the last one takes rae's tabs out of the group. A group its user has renamed is theirs,
// and so are the tabs they put in it.
async function leave(tabIds) {
  tabIds.forEach((id) => mine.add(id));
  if (--runs > 0) return runs;
  await last;
  for (const { id } of await chrome.tabGroups.query(LOOK)) {
    const tabs = (await chrome.tabs.query({ groupId: id })).filter((tab) => mine.has(tab.id));
    if (tabs.length) await patiently(() => chrome.tabs.ungroup(tabs.map((tab) => tab.id))).catch(() => {});
  }
  return runs;
}
