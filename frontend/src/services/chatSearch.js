export function chatsMatching(chats, term) {
  const wanted = term.trim().toLowerCase();
  return chats.filter((chat) => chat.title.toLowerCase().includes(wanted));
}
