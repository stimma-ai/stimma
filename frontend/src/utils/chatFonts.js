import axios from 'axios'

export function isChatFont(file) {
  return /\.(ttf|otf)$/i.test(file.name)
}

export async function uploadChatFont(chatId, file) {
  const form = new FormData()
  form.append('file', file)
  const { data } = await axios.post(`/api/chats/${chatId}/files/font`, form)
  return { filename: data.filename, workspace_ref: data }
}
