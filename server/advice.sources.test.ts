import { beforeEach, describe, expect, it, vi } from "vitest";

const mocked = vi.hoisted(() => ({
  entries: [] as { category: string; section: string; title: string; content: string; sourceName: string; sourceUrl: string; sourceScope: string }[],
  prompts: [] as string[],
  mode: "valid" as "valid" | "unavailable" | "malformed",
  hasStage: true,
}));

vi.mock("./db", () => ({
  listKnowledgeEntries: async () => mocked.entries,
  listRoles: async () => [{ name: "主持人", strategy: "虛構角色策略" }],
  getConversationStage: async () => mocked.hasStage ? { stage: "破冰", layer: 1, coreFocus: "虛構局別", topicGuidance: "虛構話題", cautions: "虛構提醒" } : undefined,
  listConversationStages: async () => [],
}));
vi.mock("./_core/llm", () => ({
  listLLMModels: async () => ({ data: [{ id: "fixture" }] }),
  invokeLLM: async (args: { messages: { content: string }[]; response_format: { json_schema: { name: string } } }) => {
    mocked.prompts.push(args.messages[1].content);
    if (mocked.mode === "unavailable") throw new Error("fixture unavailable");
    const advice = { executiveSummary: "fixture summary", postDinnerSummary: "fixture notes", suggestedTopics: [{ title: "fixture", question: "question", reasoning: "reason" }], roleStrategy: [], riskWatch: [], reflectionPrompts: ["one", "two"] };
    const scenario = { knownContext: ["known"], assumptions: ["unknown"], clarificationQuestions: [{ question: "question", reason: "reason", field: "objective" }], attentionPoints: ["watch"], nextStep: "next" };
    return { choices: [{ message: { content: mocked.mode === "malformed" ? "{}" : JSON.stringify(args.response_format.json_schema.name === "dinner_advice" ? advice : scenario) } }] };
  },
}));
import { adviceRouter } from "./routers/advice";
import { type TrpcContext } from "./_core/context";

const input = { guestCount: "2人", cuisine: "西餐", timeSlot: "午餐", stage: "破冰", layer: 1, objective: "虛構目標" } as const;
const caller = () => adviceRouter.createCaller({ user: null } as TrpcContext);
const fixture = (category: string, name: string, n: number) => Array.from({ length: n }, (_, i) => ({
  category, section: "fixture-section", title: `fixture-${name}-${i + 1}`, content: `fixture-text-${name}-${i + 1}`, sourceName: `fixture-name-${name}-${i + 1}`, sourceUrl: `https://example.invalid/${name}/${i + 1}`, sourceScope: `fixture-scope-${name}-${i + 1}`,
}));
function setEntries(course: number, research: number) {
  const courses = fixture("課程", "C", course);
  const supplementary = fixture("研究補充", "R", research);
  // Interleave inputs to check required stable within-category ordering.
  mocked.entries = Array.from({ length: Math.max(course, research) }, (_, i) => [supplementary[i], courses[i]].filter(Boolean)).flat();
  return [...courses.slice(0, 4), ...supplementary.slice(0, 3)];
}
beforeEach(() => { mocked.prompts = []; mocked.entries = []; mocked.mode = "valid"; mocked.hasStage = true; });

describe("智慧建議來源清單的真實 tRPC 邊界", () => {
  for (const method of ["generate", "assessScenario"] as const) {
    for (const [course, research] of [[4, 3], [6, 5], [0, 3], [3, 0], [2, 2]]) {
      it(`${method}: actual supplied context matches returned list (${course}+${research})`, async () => {
        const expected = setEntries(course, research);
        const result = await caller()[method](input);
        expect(mocked.prompts).toHaveLength(1);
        const prompt = mocked.prompts[0];
        const provided = [...prompt.matchAll(/【fixture-section｜(.*?)】/g)].map(m => m[1]);
        expect(provided).toEqual(expected.map(e => e.title));
        expect(result.sourceTitles).toEqual(provided);
        expect(result.sourceContext).toBe("model_context");
        expect(result.sourceReferences).toEqual(expected.map(({ title, sourceName, sourceUrl, sourceScope }) => ({ title, sourceName, sourceUrl, sourceScope })));
        expect(result.sourceStage).toEqual({ stage: "破冰", layer: 1, coreFocus: "虛構局別" });
      });
    }
    for (const mode of ["unavailable", "malformed"] as const) {
      it(`${method}: ${mode} only lists deterministic fallback entries`, async () => {
        const selected = setEntries(4, 3);
        mocked.mode = mode;
        const result = await caller()[method](input);
        const used = selected.slice(0, method === "generate" ? 4 : 1);
        expect(mocked.prompts).toHaveLength(1);
        expect(result.sourceTitles).toEqual(used.map(e => e.title));
        expect(result.sourceContext).toBe("fallback_context");
        expect(result.sourceReferences.map(e => e.sourceUrl)).toEqual(used.map(e => e.sourceUrl));
        if ("suggestedTopics" in result) expect(result.suggestedTopics.map(t => t.title)).toEqual(used.map(e => e.section + "｜" + e.title));
        else expect(result.attentionPoints.join("\n")).toContain(used[0].title);
        expect(result.sourceStage.coreFocus).toBe("虛構局別");
      });
    }
    it(`${method}: no entries or stage means no provider call`, async () => {
      await expect(caller()[method](input)).rejects.toMatchObject({ code: "PRECONDITION_FAILED" });
      setEntries(1, 0);
      mocked.hasStage = false;
      await expect(caller()[method](input)).rejects.toMatchObject({ code: "PRECONDITION_FAILED" });
      expect(mocked.prompts).toHaveLength(0);
    });
  }
});
