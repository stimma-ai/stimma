"""Ask the user a clarifying question."""

from ..tools_registry import tool, ToolParameter


@tool(
    name="ask_user",
    description=(
        "Ask the user a structured multiple-choice question. "
        "Always provide 2-4 clear options with short labels and descriptions. "
        "The user can also type a free-form answer instead of picking an option. "
        "When the question is about something you wrote (a script, lyrics, a plan, a draft), put all of it in `content`: "
        "the user can't see your thinking or your files, so anything left out of it is invisible to them. "
        "For visual decisions, attach a picture to every option: `media_id` for existing library media, "
        "or `path` for a workspace image. Use the candidate itself, or preview the actual artwork with "
        "each proposed color, background or treatment, so the user can judge what changes. "
        "The options render as picture tiles; they replace a separate `show` of the candidates. "
        "For decisions about sound or motion (a voice, music, a video take), attach each option's audio or video clip the same way: "
        "the user can play every clip inside the question before choosing. "
        "If you need more than one clarification, strongly prefer a single grouped questionnaire via `questions` instead of multiple sequential ask_user calls. "
        "Only ask questions one-by-one when later questions truly depend on the earlier answer."
    ),
    parameters=[
        ToolParameter(
            name="question",
            type="string",
            description="The question to ask the user. Should be clear and specific.",
        ),
        ToolParameter(
            name="content",
            type="string",
            description="The full text the question is about (the script, lyrics, plan or draft), in Markdown. "
                        "Shown to the user as a message above the question. Don't repeat it in your own message.",
            required=False,
        ),
        ToolParameter(
            name="options",
            type="array",
            description="2-4 options for the user to choose from.",
            required=False,
            items={
                "type": "object",
                "properties": {
                    "label": {"type": "string", "description": "Short option name (1-5 words)"},
                    "description": {"type": "string", "description": "Brief explanation of this option"},
                    "media_id": {"type": "integer", "description": "Optional library media id of this option's picture, audio or video"},
                    "path": {"type": "string", "description": "Optional workspace file path of this option's picture, audio or video (saved to the library for you)"},
                },
                "required": ["label", "description"],
            },
        ),
        ToolParameter(
            name="question_index",
            type="integer",
            description="Optional 1-based index of this question within a planned multi-question clarification sequence.",
            required=False,
        ),
        ToolParameter(
            name="question_total",
            type="integer",
            description="Optional total number of questions in the planned clarification sequence.",
            required=False,
        ),
        ToolParameter(
            name="question_plan",
            type="array",
            description="Optional short labels for the full question sequence in order, so the UI can show what is coming next.",
            required=False,
            items={
                "type": "string",
                "description": "Short label for one clarification question in the sequence",
            },
        ),
        ToolParameter(
            name="questions",
            type="array",
            description="Optional grouped questionnaire. Use this instead of separate ask_user calls when you need multiple short clarifications at once.",
            required=False,
            items={
                "type": "object",
                "properties": {
                    "title": {"type": "string", "description": "Optional short tab title (1-2 words preferred)"},
                    "question": {"type": "string", "description": "The question to ask"},
                    "options": {
                        "type": "array",
                        "description": "2-4 options for this question",
                        "items": {
                            "type": "object",
                            "properties": {
                                "label": {"type": "string", "description": "Short option name (1-5 words)"},
                                "description": {"type": "string", "description": "Brief explanation of this option"},
                                "media_id": {"type": "integer", "description": "Optional library media id of this option's picture, audio or video"},
                    "path": {"type": "string", "description": "Optional workspace file path of this option's picture, audio or video (saved to the library for you)"},
                            },
                            "required": ["label", "description"],
                        },
                    },
                },
                "required": ["question", "options"],
            },
        ),
    ],
    scope="both",
)
async def ask_user(question: str, **kwargs) -> str:
    return question
