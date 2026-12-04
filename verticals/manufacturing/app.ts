import type { AppDefinition } from "../../config/app-contract.ts";

export const app = {
  "id": "manufacturing",
  "name": "Manufacturing",
  "shortName": "Manufacturing",
  "description": "Manufacturing operations and maintenance workflows.",
  "iconKey": "Factory",
  "categories": [{"id": "maintenance", "label": "Plant maintenance", "iconKey": "Factory"}],
  "catalog": [{"demoId": "maintenance-assistant", "categoryId": "maintenance", "featured": true}],
  "defaultStory": [],
  "context": null,
  "storyId": null
} satisfies AppDefinition;
