import type { AppDefinition } from "../../config/app-contract.ts";

export const app = {
  id: "horizontal",
  name: "Horizontal",
  shortName: "Horizontal",
  description: "Cross-industry AI workflows for shared business and technology needs.",
  iconKey: "Boxes",
  categories: [{"id": "knowledge-management", "label": "Employee knowledge", "iconKey": "Boxes"}],
  catalog: [{"demoId": "enterprise-knowledge", "categoryId": "knowledge-management", "featured": true}],
  defaultStory: [],
  context: null,
  storyId: null,
} satisfies AppDefinition;
