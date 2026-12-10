import api from "../api/axios";
import { postImageCaptionTurn } from "./imageCaptionAssistantRequest";

const imageCaptionAssistantService = {
  generateTurn(payload, options) {
    return postImageCaptionTurn(api, payload, options);
  },
};

export default imageCaptionAssistantService;
