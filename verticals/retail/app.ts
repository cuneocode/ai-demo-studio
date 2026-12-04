import type { AppDefinition } from "../../config/app-contract.ts";

export const app = {
  "id": "retail",
  "name": "Retail",
  "shortName": "Retail",
  "description": "Retail operations and customer workflows.",
  "iconKey": "ShoppingBag",
  "categories": [{"id": "customer-experience", "label": "Customer experience", "iconKey": "ShoppingBag"}],
  "catalog": [{"demoId": "shopping-assistant", "categoryId": "customer-experience", "featured": true}],
  "defaultStory": [],
  "context": null,
  "storyId": null
} satisfies AppDefinition;
