"""
title: 改善しない
description: この会話を、改善役が見て直す対象から外します。途中からオンにしても、会話全体が外れます。
"""
# A toggle in the chat's input box. It does nothing to the message: the agora
# pipe reads whether it is on (the request's filter_ids).


class Filter:
    def __init__(self):
        self.toggle = True
        self.icon = ("data:image/svg+xml;utf8,<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 24 24' fill='none' "
                     "stroke='currentColor' stroke-width='2' stroke-linecap='round' stroke-linejoin='round'>"
                     "<path d='M21 12a9 9 0 1 1-3-6.7L21 8'/><path d='M21 3v5h-5'/><path d='M4 4l16 16'/></svg>")

    async def inlet(self, body: dict) -> dict:
        return body
