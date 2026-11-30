"""Desktop and Douyin publishing tools retain their historical catalog positions."""


class PublishingTools:
    name = "publish"
    insert_before = "computer"

    def register(self, registry):
        registry.add_tool_catalog(self)
        registry.add_tool_catalog(DouyinPublishing())

    def tools(self):
        from publish.desktop_tool import desktop_publish_tool
        return [desktop_publish_tool]


class DouyinPublishing:
    name = "publish.douyin"
    insert_before = "desktop_login"

    def tools(self):
        from publish.douyin_tool import douyin_publish_tool
        return [douyin_publish_tool]
