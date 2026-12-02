import os
import re

import httpx

from .config import required, setting
from .profiles import PARAMETERS, pick

VENICE_URL = "https://api.venice.ai/api/v1/chat/completions"
BUFFER_URL = "https://api.buffer.com"


class ServiceError(Exception):
    pass


class PostRejected(ServiceError):
    """Buffer explicitly rejected the mutation before creating a post."""


class TextGenerator:
    def __init__(self, client: httpx.AsyncClient):
        self.client = client
        
    async def generate(self, topic: str, profile=None) -> str:
        provider = profile.provider if profile else "VENICE"
        if provider == "VENICE":
            url = VENICE_URL
            key = required("VENICE_API_KEY")
        else:
            url = required(f"AI_{provider}_URL")
            if not url.startswith("https://"):
                raise ValueError("Для API требуется адрес HTTPS.")
            key = required(f"AI_{provider}_KEY")
        model = profile.model if profile else setting("VENICE_MODEL")
        instruction = profile.instructions if profile else ""
        characters = pick(profile.characters, int) if profile else 280
        length_instruction = f"Максимум {characters} символов. " if characters else ""
        generation = {"max_tokens": 256}
        if profile:
            generation = {key: pick(getattr(profile, key), PARAMETERS[key][1]) for key in PARAMETERS
                          if key != "characters" and getattr(profile, key) is not None}
        try:
            response = await self.client.post(
                url,
                headers={"Authorization": f"Bearer {key}"},
                json={
                    "model": model,
                    "messages": [
                        {
                            "role": "system",
                            "content": (
                                "Напиши текст одного поста для X на языке задания. "
                                f"{length_instruction}Верни только текст поста. " + instruction
                            ),
                        },
                        {"role": "user", "content": topic},
                    ],
                    **generation,
                    **({"venice_parameters": {"include_venice_system_prompt": False}} if provider == "VENICE" else {}),
                },
                timeout=60,
            )
            response.raise_for_status()
            result = response.json()["choices"][0]["message"]["content"].strip()
            if result:
                if characters and len(result) > characters:
                    raise ServiceError(
                        f"ИИ вернул {len(result)} символов при лимите {characters}. "
                        "Попробуй ещё раз или измени лимит в параметрах ИИ."
                    )
                return result
        except httpx.HTTPStatusError as error:
            raise ServiceError(f"{provider} вернул HTTP {error.response.status_code}.") from None
        except (httpx.RequestError, ValueError, KeyError, TypeError, IndexError, AttributeError):
            pass
        raise ServiceError(f"{provider} не вернул текст поста.")


class Buffer:
    def __init__(self, client: httpx.AsyncClient, key=None):
        self.client = client
        self.key = key or required("BUFFER_API_KEY")
        self.rate_windows = []

    @classmethod
    def connections(cls, client):
        connections = {"DEFAULT": cls(client)}
        seen = {connections["DEFAULT"].key}
        for variable in sorted(os.environ):
            candidate = re.fullmatch(r"BUFFER_([A-Z0-9]{1,12})_API_KEY", variable)
            if candidate and candidate[1] != "DEFAULT":
                key = setting(variable)
                if key and key not in seen:
                    connections[candidate[1]] = cls(client, key)
                    seen.add(key)
        return connections

    async def query(self, query: str, **variables) -> dict:
        try:
            response = await self.client.post(
                BUFFER_URL,
                headers={"Authorization": f"Bearer {self.key}"},
                json={"query": query, "variables": variables},
                timeout=15,
            )
            headers = response.headers
            policies = {name: (int(quota), int(window)) for name, quota, window in re.findall(
                r'"([^"]+)";\s*q=(\d+);\s*w=(\d+)', headers.get("RateLimit-Policy", "")
            )}
            self.rate_windows = [
                (policies[name][1], policies[name][0] - int(remaining), policies[name][0])
                for name, remaining in re.findall(r'"([^"]+)";\s*r=(\d+)', headers.get("RateLimit", ""))
                if name in policies
            ]
            response.raise_for_status()
            result = response.json()
            if not result.get("errors") and isinstance(result.get("data"), dict):
                return result["data"]
        except httpx.HTTPStatusError as error:
            raise ServiceError(f"Buffer вернул HTTP {error.response.status_code}.") from None
        except (httpx.RequestError, ValueError, AttributeError):
            pass
        raise ServiceError("Buffer не вернул ожидаемый ответ.")

    async def channels(self):
        data = await self.query("{ account { organizations { id } } }")
        for org in data["account"]["organizations"]:
            data = await self.query(
                """query Channels($input: ChannelsInput!) {
                    channels(input: $input) { id name displayName service isLocked isDisconnected }
                }""",
                input={"organizationId": org["id"]},
            )
            for channel in data["channels"]:
                if channel["service"] == "twitter" and not channel["isLocked"] and not channel["isDisconnected"]:
                    yield channel

    async def usage(self, channel_id):
        data = await self.query(
            """query Usage($channel: ChannelInput!, $daily: DailyPostingLimitsInput!) {
                channel(input: $channel) { id name displayName organizationId }
                dailyPostingLimits(input: $daily) { limit sent scheduled }
                account { name email organizations { id name } }
            }""", channel={"id": channel_id}, daily={"channelIds": [channel_id]},
        )
        channel = data["channel"]
        account = data["account"]
        channel["buffer_account"] = account.get("name") or account.get("email")
        channel["buffer_org"] = next((org["name"] for org in account["organizations"]
                                       if org["id"] == channel["organizationId"]), "")
        queued = 0
        after = None
        while True:
            page = await self.query(
                """query Queue($input: PostsInput!, $after: String) {
                    posts(first: 100, after: $after, input: $input) {
                        edges { cursor } pageInfo { endCursor hasNextPage }
                    }
                }""", after=after, input={"organizationId": channel["organizationId"],
                    "filter": {"channelIds": [channel_id], "status": ["scheduled"]}},
            )
            posts = page["posts"]
            queued += len(posts["edges"])
            if not posts["pageInfo"]["hasNextPage"]:
                break
            after = posts["pageInfo"]["endCursor"]
        return channel, data["dailyPostingLimits"], queued, self.rate_windows

    async def channel_name(self, channel_id: str) -> str:
        data = await self.query(
            """query Channel($input: ChannelInput!) {
                channel(input: $input) { name service }
            }""",
            input={"id": channel_id},
        )
        channel = data["channel"]
        if channel["service"] != "twitter":
            raise ValueError("BUFFER_CHANNEL_ID должен указывать на профиль X.")
        return channel["name"] or channel_id

    async def publish(self, channel_id: str, text: str, photo_url=None, *, video=False) -> dict:
        data = await self.query(
            """mutation Publish($input: CreatePostInput!) {
                createPost(input: $input) {
                    __typename
                    ... on PostActionSuccess { post { id status externalLink } }
                    ... on MutationError { message }
                }
            }""",
            input={
                "channelId": channel_id,
                **({"text": text} if text else {}),
                "mode": "shareNow",
                "schedulingType": "automatic",
                **({"assets": [{"video" if video else "image": {"url": photo_url}}]} if photo_url else {}),
            },
        )
        result = data.get("createPost") or {}
        if result.get("__typename") == "PostActionSuccess" and result.get("post", {}).get("id"):
            return result["post"]
        if result.get("message"):
            raise PostRejected(f"Buffer отклонил пост. {result['message'][:400]}")
        raise ServiceError("Buffer не подтвердил создание поста.")

    async def status(self, post_id: str) -> dict:
        data = await self.query(
            """query Status($input: PostInput!) {
                post(input: $input) { status externalLink }
            }""",
            input={"id": post_id},
        )
        return data["post"]

