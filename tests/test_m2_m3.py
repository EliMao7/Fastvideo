"""m2 资产库 + m3 分镜：锚定生成与失败重试。"""

from pathlib import Path

import pytest

from fastvideo4.core.schema import Asset, BaseInfo
from fastvideo4.modules.m2_assets import build_assets
from fastvideo4.modules.m3_storyboard import build_storyboard
from fastvideo4.providers.base import ProviderError
from fastvideo4.providers.fake import FakeT2IProvider, FakeVLMProvider, fake_script


async def test_build_assets_registers_all(cfg, storage, ledger):
    script = fake_script(BaseInfo(topic="t"))
    assets = await build_assets(cfg, FakeT2IProvider(), script, storage, ledger)
    # 2 角色 + 3 场景
    assert len(assets) == 5
    assert all(a.uri and Asset(**a.model_dump()).uri for a in assets.values())
    assert storage.exists("asset_registry.json")


async def test_build_assets_only_draws_just_that_asset(cfg, storage, ledger):
    """单卡「生成」= 只画那一张：别人的缺口仍然缺着（那是「开始生成」的活）。

    此前 `only` 只在"文件已在盘上"那条分支里被查到，缺口在更早的存在性检查处
    返回 None，于是点一张卡把所有缺图的角色重画一遍（多烧钱 + 别人换脸）。
    """
    script = fake_script(BaseInfo(topic="t"))
    await build_assets(
        cfg,
        FakeT2IProvider(),
        script,
        storage,
        ledger,
        kinds={"character"},
        only={"c1"},
    )
    drawn = {e.note for e in ledger.entries}
    assert drawn == {"char:c1"}
    assert (storage.path("assets", "char_c1.png")).is_file()
    assert not (storage.path("assets", "char_c2.png")).exists()  # 缺口没被顺手补


async def test_build_assets_only_leaves_unregistered_existing_alone(cfg, storage, ledger):
    """点名只画一张时，**名单外**的一张都不许重画（哪怕登记表被删了、哪怕它看着像缺口）。

    上传替换走的是 uploads.json，登记表里可能压根没有这一条；旧逻辑把它当成"缺口"重画，
    人上传的定妆照就这么被模型覆盖了。名单内那一张则是用户明确按了「▶」——现在要重画
    （并以它的旧图为参考），所以断言从"零笔花费"改成"只有点名的那张花钱"。
    """
    script = fake_script(BaseInfo(topic="t"))
    t2i = FakeT2IProvider()
    await build_assets(cfg, t2i, script, storage, ledger)
    before = {p.name: p.read_bytes() for p in (storage.root / "assets").glob("char_*.png")}
    (storage.root / "asset_registry.json").unlink()  # 模拟：图在盘上、登记表没了
    ledger.entries.clear()

    await build_assets(
        cfg, FakeT2IProvider(), script, storage, ledger, kinds={"character"}, only={"c1"}
    )
    assert [e.note for e in ledger.entries] == ["char:c1"], [e.note for e in ledger.entries]
    after = {p.name: p.read_bytes() for p in (storage.root / "assets").glob("char_*.png")}
    others = set(before) - {"char_c1.png"}
    assert all(after[n] == before[n] for n in others), "名单外的一张都不许动"
    assert after["char_c1.png"] != before["char_c1.png"], "点名的这张必须真的重画了"
    assert (storage.root / "assets" / "char_c1.orig.png").is_file(), (
        "原图要留底，卡片上的「↩ 恢复」才回得去"
    )


async def test_asset_retry_then_success(cfg, storage, ledger):
    script = fake_script(BaseInfo(topic="t"))
    t2i = FakeT2IProvider(fail_first=1)  # 首个资产失败一次 → 重试成功
    assets = await build_assets(cfg, t2i, script, storage, ledger)
    assert len(assets) == 5


async def test_asset_failure_blocks(cfg, storage, ledger):
    script = fake_script(BaseInfo(topic="t"))
    t2i = FakeT2IProvider(fail_first=999)  # 永远失败 → 阻断（资产不可降级）
    with pytest.raises(ProviderError):
        await build_assets(cfg, t2i, script, storage, ledger)


async def test_storyboard_frames_for_all_shots(cfg, storage, ledger):
    script = fake_script(BaseInfo(topic="t"))
    t2i = FakeT2IProvider()
    assets = await build_assets(cfg, t2i, script, storage, ledger)
    frames = await build_storyboard(
        cfg, t2i, script, assets, storage, ledger, vlm=FakeVLMProvider()
    )
    assert len(frames) == script.shot_count()
    for shot in script.all_shots():
        assert frames[shot.shot_id].endswith(".png")
        assert shot.visual_prompt  # 提示词已回写


async def test_storyboard_regen_on_vlm_reject(cfg, storage, ledger):
    script = fake_script(BaseInfo(topic="t"))
    t2i = FakeT2IProvider()
    assets = await build_assets(cfg, t2i, script, storage, ledger)
    frames = await build_storyboard(
        cfg, t2i, script, assets, storage, ledger, vlm=FakeVLMProvider(always_pass=False)
    )
    assert len(frames) == script.shot_count()  # 驳回后重生成仍交付


# ───────────────── P0/P1 质量修复回归 ─────────────────


async def test_storyboard_distills_meta_prompt(cfg, storage, ledger):
    """元提示词必须经 TEXT 蒸馏（此前"你是AI绘画提示词专家…要求1-6"全文直塞绘图模型）。"""
    from fastvideo4.providers.fake import FakeTextProvider

    script = fake_script(BaseInfo(topic="t"))
    t2i = FakeT2IProvider()
    assets = await build_assets(cfg, t2i, script, storage, ledger)
    text = FakeTextProvider(scripted=["清晨街道，阳光斜射，白衬衫青年边走边打电话，中景"])
    frames = await build_storyboard(cfg, t2i, script, assets, storage, ledger, text=text)
    assert len(frames) == script.shot_count()
    first = next(iter(script.all_shots()))
    assert "清晨街道" in first.visual_prompt
    assert "你是" not in first.visual_prompt and "要求：" not in first.visual_prompt
    # 蒸馏调用入账（≈¥0.03/镜）
    assert any("distill:" in e.note for e in ledger.entries)


async def test_storyboard_distill_failure_falls_back(cfg, storage, ledger):
    """蒸馏失败退化原文，绝不阻塞管线。"""
    from fastvideo4.providers.fake import FakeTextProvider

    class BrokenText(FakeTextProvider):
        async def chat(self, messages, json_schema=None, **kw):
            raise RuntimeError("boom")

    script = fake_script(BaseInfo(topic="t"))
    t2i = FakeT2IProvider()
    assets = await build_assets(cfg, t2i, script, storage, ledger)
    frames = await build_storyboard(cfg, t2i, script, assets, storage, ledger, text=BrokenText())
    assert len(frames) == script.shot_count()
    events = [e for e in storage.read_events() if e.get("status") == "distill_fallback"]
    assert events  # 退化路径留痕


async def test_storyboard_regen_keeps_aspect_size(cfg, storage, ledger):
    """驳回重生成必须继承画幅 size（此前漏传 → 落 1024² 方图毁掉 9:16 构图）且入账。"""
    script = fake_script(BaseInfo(topic="t"))

    class SizeSpyT2I(FakeT2IProvider):
        def __init__(self):
            super().__init__()
            self.sizes: list[str] = []

        async def generate(self, prompt, *, size="1024*1024", **kw):
            self.sizes.append(size)
            return await super().generate(prompt, size=size, **kw)

    t2i = SizeSpyT2I()
    assets = await build_assets(cfg, t2i, script, storage, ledger)
    await build_storyboard(
        cfg, t2i, script, assets, storage, ledger, vlm=FakeVLMProvider(always_pass=False)
    )
    assert t2i.sizes and all(s == "720*1280" for s in t2i.sizes)
    # 重生成入账（此前静默免费重试 → 熔断失真）
    assert any("sb_retry:" in e.note for e in ledger.entries)


async def test_storyboard_check_sends_reference_image(cfg, storage, ledger):
    """一致性检查送双图（参考立绘在前 + 首帧在后）——此前单图评审与 rubric 承诺不符。"""
    script = fake_script(BaseInfo(topic="t"))
    t2i = FakeT2IProvider()
    assets = await build_assets(cfg, t2i, script, storage, ledger)

    class CapturingVLM(FakeVLMProvider):
        def __init__(self):
            super().__init__()
            self.seen: list[list] = []

        async def review(self, media, *, rubric, dest=None):
            self.seen.append([Path(m).name for m in media])
            return await super().review(media, rubric=rubric, dest=dest)

    vlm = CapturingVLM()
    await build_storyboard(cfg, t2i, script, assets, storage, ledger, vlm=vlm)
    assert vlm.seen, "一致性抽查未执行"
    for names in vlm.seen:
        assert len(names) == 2
        assert names[0].startswith("char_")  # 参考立绘在前
        assert names[1].startswith("shot_")  # 首帧在后


async def test_asset_best_of_n_picks_via_vlm(cfg, storage, ledger):
    """角色立绘抽卡选优：2 候选 + VLM 打分取最高（场景图维持单候选）。"""
    cfg.asset_candidates = 2
    script = fake_script(BaseInfo(topic="t"))

    class CountingT2I(FakeT2IProvider):
        def __init__(self):
            super().__init__()
            self.calls = 0

        async def generate(self, prompt, **kw):
            self.calls += 1
            return await super().generate(prompt, **kw)

    class ScoringVLM(FakeVLMProvider):
        """递增打分：后出的候选总是更高分 → 验证选优真的在选。"""

        def __init__(self):
            super().__init__()
            self.n = 0
            self.scored: list[str] = []

        async def review(self, media, *, rubric, dest=None):
            from fastvideo4.core.schema import ReviewResult

            self.n += 1
            self.scored.append(Path(media[0]).name)
            return ReviewResult(passed=True, score=self.n / 10, feedback="", rubric=rubric)

    t2i = CountingT2I()
    vlm = ScoringVLM()
    assets = await build_assets(cfg, t2i, script, storage, ledger, vlm=vlm)
    assert len(assets) == 5
    assert t2i.calls == 2 * 2 + 3  # 角色×2候选 + 场景×1
    assert vlm.scored == [
        "_cand_char_c1_t0_0.png",
        "_cand_char_c1_t0_1.png",
        "_cand_char_c2_t0_0.png",
        "_cand_char_c2_t0_1.png",
    ]
    a = storage.dir("assets")
    # 最优候选(得分最高的 _1)**复制**到正式路径；全部候选留盘（供 ✔ 人工改选）。
    # 原实现用 rename：Windows 上候选图被文件请求/杀软瞬时握住即抛 WinError 32，
    # 实测把整条 cinema run 打死在 art 阶段（run_20261002_132909）。
    assert (a / "char_c1.png").exists() and (a / "_cand_char_c1_t0_1.png").exists()
    assert (a / "_cand_char_c1_t0_0.png").exists()
    assert (a / "char_c1.png").read_bytes() == (a / "_cand_char_c1_t0_1.png").read_bytes()
    assert any("char_qc:" in e.note for e in ledger.entries)


async def test_storyboard_survives_flaky_judge(cfg, storage, ledger):
    """裁判回残缺 JSON（ReviewParseError）时，已付费的出帧步骤不得 abort。

    实测（run_20261002_235904 的 server_spawn.log）：qwen-vl-max 某次只回
    passed+feedback、缺 score → review() 抛 ReviewParseError → 整个 storyboard
    步骤在出帧之后崩掉，用户再点一次逐步又付一遍钱。抽查是质量增益不是前置条件。
    """
    from fastvideo4.providers.base import ReviewParseError

    class FlakyVLM(FakeVLMProvider):
        async def review(self, media, *, rubric, dest=None):
            raise ReviewParseError('评审 JSON 缺 passed/score 字段: {"passed": true}')

    script = fake_script(BaseInfo(topic="t"))
    t2i = FakeT2IProvider()
    assets = await build_assets(cfg, t2i, script, storage, ledger)
    frames = await build_storyboard(cfg, t2i, script, assets, storage, ledger, vlm=FlakyVLM())
    assert len(frames) == script.shot_count(), "裁判抽风不该吃掉已出的帧"
    deg = storage.read_degradations()
    assert any(d.get("what") == "consistency_check_unavailable" for d in deg), (
        "跳过抽查必须留痕，不能静默"
    )


def test_scene_prompt_is_background_only_and_strips_characters():
    """场景概念图必须是纯背景：summary 里带角色名/动作的子句要整句删掉。

    t2i 对"画面里有什么"的服从度远高于对"没有什么"——正文写着"猪八戒拉着唐僧"，
    尾缀一句"无人物"压不住。而这张图现在是场景级生成的 reference_image（提示词里
    写明"空景背景（图中无人）"），图里若带了人，每个镜头都会多出路人。
    """
    from fastvideo4.core.config import AppConfig
    from fastvideo4.core.schema import BaseInfo, Character, Scene, Script
    from fastvideo4.modules.m2_assets import scene_background_prompt

    script = Script(
        base_info=BaseInfo(topic="t"),
        characters=[Character(character_id="c1", name="唐僧", appearance="白衣")],
        scenes=[
            Scene(
                scene_id="s1",
                title="街",
                location="女儿国街道",
                time_of_day="日",
                summary="街道繁华，猪八戒拉着唐僧的袖子不肯走，灯笼高挂，夜色温暖",
            )
        ],
    )
    p = scene_background_prompt(AppConfig(fake=True), script, script.scenes[0])
    assert "唐僧" not in p and "猪八戒" not in p, p
    assert "街道繁华" in p and "灯笼高挂" in p, "不带人物的氛围子句要保留"
    assert p.startswith("空景场景概念图") and "没有任何人物" in p


def test_scene_prompt_rejects_plot_fragments_and_portrait_style_words():
    """空景提示词必须挡住四类泄漏：剧情残片、人像风格词、"真人"、构图句里的"演员/人物"。

    2026-10-14 在真实 run（女儿国）上实测到的形状：
    - summary 切成小句后，"拒绝前行""瞬间也被迷住，忘记了自己的身份和誓言""打破僵局"
      这些**人的动作与心理状态**通过了旧黑名单（不含人名，也不含"走/说/看"那批字），
      于是被当成"氛围与陈设"塞进背景图 —— 模型照着就会往画面里补人；
    - 风格锚里带着"自然皮肤纹理 / realistic human skin"，那是定妆照的写法，
      对空景等于正向强调皮肤；
    - "真人写实电影剧照"里的"真人"同理：本意是压住卡通感，但 t2i 读到"真人"
      就可能摆一个人，与开头"没有任何人物"直接对撞；
    - 收尾那句"构图留给**演员**站位…留出**人物**将要站立的区域"正向提人了两次。
    判据收成一句话：**正向描述里不许出现人**（开头那句固定否定式除外）。
    """
    import re

    from fastvideo4.core.config import AppConfig
    from fastvideo4.core.schema import BaseInfo, Character, Scene, Script
    from fastvideo4.modules.m2_assets import scene_background_prompt

    cfg = AppConfig(fake=True)
    cfg.style_suffix = (
        "真人写实电影剧照，院线级画质，自然皮肤纹理，电影级三点布光，"
        "photorealistic live-action film still, realistic human skin, no CGI look"
    )
    script = Script(
        base_info=BaseInfo(topic="t"),
        characters=[
            Character(character_id="char_bajie", name="猪八戒", appearance="黑帽"),
            Character(character_id="char_queen", name="女儿国国王", appearance="红袍"),
        ],
        scenes=[
            Scene(
                scene_id="scene_1",
                title="八戒滞留女儿国街头",
                location="女儿国街道",
                time_of_day="日",
                summary="猪八戒被路边的美女吸引，拒绝前行，唐僧试图劝诫；瞬间也被迷住，"
                "忘记了自己的身份和誓言；打破僵局",
            )
        ],
    )
    p = scene_background_prompt(cfg, script, script.scenes[0])

    for leak in ("猪八戒", "唐僧", "女儿国国王", "char_bajie"):
        assert leak not in p, f"角色名泄漏进正向描述：{leak}"
    for frag in ("拒绝前行", "迷住", "忘记", "誓言", "僵局", "劝诫", "吸引"):
        assert frag not in p, f"剧情/心理残片被当成空间描述：{frag}"
    assert "真人" not in p, f'"真人" 是正向提人词：{p}'
    assert "皮肤" not in p and "skin" not in p.lower(), f"人像风格词没剥掉：{p}"
    assert "演员" not in p and "站位" not in p, "构图句正向提人"
    assert not re.search(r"[,，]\s*[,，]", p), f"剥词后留下悬空逗号：{p}"
    # 否定式那句仍在开头固定存在（这是唯一允许出现"人物"二字的地方）
    assert p.startswith("空景场景概念图，画面中没有任何人物、人影或肢体"), p[:60]
    assert p.count("人物") == 1, f"『人物』只应出现在开头那句否定式里：{p}"
    # 地点与时间仍是主体：过滤不能把提示词滤成空壳
    assert "女儿国街道" in p and "日" in p


# ──────────── 定妆照重画：有旧图走 image2image，没旧图仍走 text2image ────────────
class RefSpyT2I(FakeT2IProvider):
    """记录每次 generate 收到的 ref_image 与 prompt（同 test_480p_face_lock.RefSpy 的形状）。"""

    def __init__(self) -> None:
        super().__init__()
        self.refs: list = []
        self.prompts: list[str] = []

    async def generate(self, prompt, **kw):  # type: ignore[override]
        self.refs.append(kw.get("ref_image"))
        self.prompts.append(prompt)
        return await super().generate(prompt, **kw)


async def test_portrait_first_draw_is_pure_text2image(cfg, storage, ledger):
    """盘上没有这张脸时不假装 image2image：没有可继承的身份，硬塞参考图只会画出一个陌生人。"""
    script = fake_script(BaseInfo(topic="t"))
    t2i = RefSpyT2I()
    assets = await build_assets(cfg, t2i, script, storage, ledger, kinds={"character"})
    assert t2i.refs == [None] * len(script.characters), t2i.refs
    assert all(a.meta["gen_mode"] == "text2image" for a in assets.values())
    assert not any("参考图为唯一依据" in p for p in t2i.prompts), t2i.prompts


async def test_portrait_redraw_uses_existing_one_as_reference(cfg, storage, ledger):
    """被血缘标脏的旧定妆照还在盘上 → 重画要拿它当身份参考图（换风格不换脸）。"""
    script = fake_script(BaseInfo(topic="t"))
    await build_assets(cfg, FakeT2IProvider(), script, storage, ledger, kinds={"character"})
    storage.mark_stale(
        [f"assets/char_{c.character_id}.png" for c in script.characters],
        reason="测试：外貌改了要重画",
    )
    t2i = RefSpyT2I()
    ledger.entries.clear()
    assets = await build_assets(cfg, t2i, script, storage, ledger, kinds={"character"})

    for ch in script.characters:
        got = t2i.refs[script.characters.index(ch)]
        assert got is not None and Path(got).name == f"char_{ch.character_id}.png", t2i.refs
        assert assets[f"char_{ch.character_id}"].meta["gen_mode"] == "image2image"
        assert (
            assets[f"char_{ch.character_id}"].meta["portrait_ref"]
            == f"assets/char_{ch.character_id}.png"
        )
    # 提示词同时带"以参考图为准"和原文字外貌 —— 缺任何一半都会走偏：
    # 只有图 → 改了外貌描述也画不回；只有文字 → 又变成凭空换脸
    assert all("参考图为唯一依据" in pr for pr in t2i.prompts), t2i.prompts
    assert all(ch.appearance in pr for ch, pr in zip(script.characters, t2i.prompts))


async def test_portrait_ref_dropped_when_provider_cannot_take_it(cfg, storage, ledger):
    """备选供应商不吃参考图：记一条可见事件后按 text2image 重画，绝不"静默丢条件"。

    事件必须存在 —— 这张新脸会被 m3 首帧、m4 场景、m6 口型一路继承下去。
    """

    class NoRefT2I(FakeT2IProvider):
        supports_reference_image = False

    script = fake_script(BaseInfo(topic="t"))
    await build_assets(cfg, FakeT2IProvider(), script, storage, ledger, kinds={"character"})
    storage.mark_stale(
        [f"assets/char_{c.character_id}.png" for c in script.characters], reason="测试"
    )
    ledger.entries.clear()
    assets = await build_assets(cfg, NoRefT2I(), script, storage, ledger, kinds={"character"})

    evs = [e for e in storage.read_events() if e.get("status") == "ref_condition_dropped"]
    assert len(evs) == len(script.characters), evs
    assert all(e["reason"] == "provider_no_capability" for e in evs), evs
    assert all(a.meta["gen_mode"] == "text2image" for a in assets.values())


async def test_portrait_candidates_also_conditioned_on_existing(cfg, storage, ledger):
    """抽卡路径同样吃参考图：否则「重画 + 抽卡」这条路会悄悄退回换脸模式。"""
    cfg.asset_candidates = 2
    script = fake_script(BaseInfo(topic="t"))
    script.characters = script.characters[:1]
    await build_assets(cfg, FakeT2IProvider(), script, storage, ledger, kinds={"character"})
    storage.mark_stale(["assets/char_c1.png"], reason="测试")
    t2i = RefSpyT2I()
    ledger.entries.clear()
    assets = await build_assets(
        cfg, t2i, script, storage, ledger, kinds={"character"}, vlm=FakeVLMProvider()
    )
    assert len(t2i.refs) == 2, t2i.refs  # 两张候选
    assert all(r is not None and Path(r).name == "char_c1.png" for r in t2i.refs), t2i.refs
    assert assets["char_c1"].meta["gen_mode"] == "image2image", assets["char_c1"].meta


async def test_uploaded_portrait_redrawn_only_when_named(cfg, storage, ledger):
    """人上传的定妆照：整批跑绝不覆盖，但**点这张卡的「▶」就要重画**（以它自己为参考）。

    两件事必须同时成立，缺一边都出过事故：
    - 覆盖 → 「换定妆照」这个动作毫无意义（用户传完点开始生成，脸又被模型换回去）；
    - 永不重画 → 点了毫无反应（2026-11-06 实测：改了描述想按新描述重画，什么也没发生）。
    """
    from fastvideo4.core.storage import original_of

    script = fake_script(BaseInfo(topic="t"))
    cid = script.characters[0].character_id
    dest = storage.path("assets", f"char_{cid}.png")
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(b"human-uploaded-face")
    storage.save_json("uploads.json", {f"assets/char_{cid}.png": {"ts": "x"}})

    # ① 整批：一张都不许碰上传的图
    await build_assets(cfg, RefSpyT2I(), script, storage, ledger, kinds={"character"})
    assert dest.read_bytes() == b"human-uploaded-face", "整批跑把人工上传的定妆照冲掉了"

    # ② 点名画这一张：必须动手，并且拿这张上传的图当身份参考
    t2i = RefSpyT2I()
    ledger.entries.clear()
    assets = await build_assets(cfg, t2i, script, storage, ledger, kinds={"character"}, only={cid})
    drawn = [e.note for e in ledger.entries if e.note and e.note.startswith("char")]
    assert drawn == [f"char:{cid}"], drawn
    assert t2i.refs[0] is not None and Path(t2i.refs[0]).name == f"char_{cid}.png", t2i.refs
    m = assets[f"char_{cid}"].meta
    assert m["gen_mode"] == "image2image", m
    ev = [e for e in storage.read_events() if e.get("status") == "portrait_redraw"]
    assert ev and ev[-1]["anchor"] == "uploaded", ev
    # 原图留底 + 上传台账都还在：「↩ 恢复」回得去，这个格子也仍归人管
    assert original_of(dest).read_bytes() == b"human-uploaded-face"
    assert storage.exists("uploads.json")


# ──────────── 场景图重画：有旧图走 image2image，没旧图仍走 text2image ────────────
# 与上面定妆照那组**一一对应**：场景图不是独立产物，它是场景片段 `reference_image` 里的
# 布景依据（提示词写着"空间结构、陈设与光线以背景参考图为准"）。以前这条永远 text2image，
# 等于每次重画都凭空换一间屋子 —— 一场戏被拆成多段时各段布景必然对不上，下游无从补救。


async def test_scene_first_draw_is_pure_text2image(cfg, storage, ledger):
    """还没有这张背景图时不假装 image2image：没有可继承的空间，硬塞参考图只会画出不存在的屋子。"""
    script = fake_script(BaseInfo(topic="t"))
    t2i = RefSpyT2I()
    assets = await build_assets(cfg, t2i, script, storage, ledger, kinds={"scene"})
    assert t2i.refs == [None] * len(script.scenes), t2i.refs
    assert all(a.meta["gen_mode"] == "text2image" for a in assets.values()), [
        a.meta for a in assets.values()
    ]
    assert not any("参考图为唯一依据" in p for p in t2i.prompts), t2i.prompts


async def test_scene_redraw_uses_existing_one_as_reference(cfg, storage, ledger):
    """被标脏的旧背景还在盘上 → 以它为**空间参考**重画：同一间屋子换光线换构图。"""
    script = fake_script(BaseInfo(topic="t"))
    await build_assets(cfg, FakeT2IProvider(), script, storage, ledger, kinds={"scene"})
    storage.mark_stale(
        [f"assets/scene_{s.scene_id}.png" for s in script.scenes],
        reason="测试：背景提示词改了要重画",
    )
    t2i = RefSpyT2I()
    ledger.entries.clear()
    assets = await build_assets(cfg, t2i, script, storage, ledger, kinds={"scene"})

    for i, sc in enumerate(script.scenes):
        got = t2i.refs[i]
        assert got is not None and Path(got).name == f"scene_{sc.scene_id}.png", t2i.refs
        m = assets[f"scene_{sc.scene_id}"].meta
        assert m["gen_mode"] == "image2image", m
        # 条件语料与文字描述必须同时在场：只有图 → 改了提示词也画不回；
        # 只有文字 → 又变成凭空换一间屋子
        assert "参考图为唯一依据" in t2i.prompts[i], t2i.prompts[i]
        assert sc.location in t2i.prompts[i], t2i.prompts[i]
        # 参考图条件绝不能把"空景"这条保命声明挤掉（背景里长出人会污染整段参考素材）
        assert "没有任何人物" in t2i.prompts[i], t2i.prompts[i]


async def test_scene_ref_dropped_when_provider_cannot_take_it(cfg, storage, ledger):
    """供应商不吃参考图：记一条可见事件后按 text2image 重画，绝不静默丢条件。

    事件必须存在 —— 这间"新屋子"会被这一场所有场景片段继承，而界面看不出差别。
    """

    class NoRefT2I(FakeT2IProvider):
        supports_reference_image = False

    script = fake_script(BaseInfo(topic="t"))
    await build_assets(cfg, FakeT2IProvider(), script, storage, ledger, kinds={"scene"})
    storage.mark_stale([f"assets/scene_{s.scene_id}.png" for s in script.scenes], reason="测试")
    ledger.entries.clear()
    assets = await build_assets(cfg, NoRefT2I(), script, storage, ledger, kinds={"scene"})

    evs = [
        e
        for e in storage.read_events()
        if e.get("status") == "ref_condition_dropped" and e.get("scene")
    ]
    assert len(evs) == len(script.scenes), evs
    assert all(e["reason"] == "provider_no_capability" for e in evs), evs
    assert all(a.meta["gen_mode"] == "text2image" for a in assets.values())


async def test_uploaded_scene_redrawn_only_when_named(cfg, storage, ledger):
    """人上传的背景图：整批跑绝不覆盖，但**点这张卡的「▶ 重画」就要动手**（以它自己为参考）。

    与定妆照同一套两难：覆盖 → 上传没意义；永不重画 → 改了提示词点了毫无反应。
    """
    from fastvideo4.core.storage import original_of

    script = fake_script(BaseInfo(topic="t"))
    sid = script.scenes[0].scene_id
    dest = storage.path("assets", f"scene_{sid}.png")
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(b"human-uploaded-room")
    storage.save_json("uploads.json", {f"assets/scene_{sid}.png": {"ts": "x"}})

    # ① 整批：不许碰上传的图
    await build_assets(cfg, RefSpyT2I(), script, storage, ledger, kinds={"scene"})
    assert dest.read_bytes() == b"human-uploaded-room", "整批跑把人工上传的场景图冲掉了"

    # ② 点名画这一场：必须动手，并拿这张上传的图当空间参考
    t2i = RefSpyT2I()
    ledger.entries.clear()
    assets = await build_assets(cfg, t2i, script, storage, ledger, kinds={"scene"}, only={sid})
    drawn = [e.note for e in ledger.entries if e.note and e.note.startswith("scene")]
    assert drawn == [f"scene:{sid}"], drawn
    assert t2i.refs[0] is not None and Path(t2i.refs[0]).name == f"scene_{sid}.png", t2i.refs
    assert assets[f"scene_{sid}"].meta["gen_mode"] == "image2image", assets[f"scene_{sid}"].meta
    ev = [e for e in storage.read_events() if e.get("status") == "scene_image_redraw"]
    assert ev and ev[-1]["anchor"] == "uploaded", ev
    # 原图留底 + 上传台账都还在：「↩ 恢复」回得去，这个格子也仍归人管
    assert original_of(dest).read_bytes() == b"human-uploaded-room"
    assert storage.exists("uploads.json")
