class Drama3Text:
    @classmethod
    def INPUT_TYPES(cls):
        return {"required": {"text": ("OREX_DRAMA3_EDITOR", {"default": ""})}}

    CATEGORY = "OreX/Prompt"
    RETURN_TYPES = ("STRING",)
    RETURN_NAMES = ("text",)
    FUNCTION = "output"

    def output(self, text):
        return (text,)


NODE_CLASS_MAPPINGS = {"OreXDrama3Text": Drama3Text}
NODE_DISPLAY_NAME_MAPPINGS = {"OreXDrama3Text": "Drama 3 Tag Editor (OreX)"}
