CSS = """
    Screen { background: #071418; color: #d7e6e8; }
    #panes { height: 1fr; min-height: 0; }
    #inbox-pane {
        width: 36; min-width: 25; max-width: 46; height: 1fr;
        border-right: tall #1d4a4f; background: #09191e;
    }
    #inbox-meta { height: 2; padding: 1 1 0 1; }
    #inbox-heading { width: 1fr; color: #5eead4; text-style: bold; }
    #inbox-count { width: auto; color: #86aeb2; }
    #search {
        margin: 0 1 1 1; background: #0e242a; color: #e6f4f3;
        border: round #28545a;
    }
    #search:focus { border: round #5eead4; background: #103037; }
    #inbox {
        height: 1fr; margin: 0 1 1 1; background: transparent;
        overflow-y: auto;
    }
    #inbox:focus { border: round #2f6f73; }
    ConversationItem {
        height: auto; min-height: 3; margin: 0 0 1 0; padding: 0 1;
        background: #0d2026; color: #d7e6e8; border-left: tall #28545a;
        overflow: hidden; text-wrap: nowrap; text-overflow: ellipsis;
    }
    ConversationItem.-highlight { background: #123a3e; border-left: tall #5eead4; }
    #inbox:focus ConversationItem.-highlight { background: #17494d; color: #ffffff; }
    #chat-pane {
        width: 1fr; height: 1fr; min-width: 0; background: #071418;
    }
    #chat-title {
        height: 2; padding: 1 2 0 2; color: #e6f4f3; text-style: bold;
        overflow: hidden; text-overflow: ellipsis;
    }
    #history-status {
        height: auto; min-height: 0; max-height: 2; padding: 0 2;
        color: #86aeb2; overflow: hidden; text-overflow: ellipsis;
    }
    #history-status.-loading { color: #5eead4; }
    #history-status.-error { color: #fecdd3; }
    #conversation {
        height: 1fr; min-height: 0; margin: 0 1; padding: 1 1;
        background: #0a1b20; color: #d7e6e8; border: round #28545a;
        scrollbar-color: #2f6f73 #0a1b20; scrollbar-size-vertical: 1;
    }
    #conversation:focus { border: round #5eead4; }
    MessageWidget {
        height: auto; width: 1fr; padding: 0 1; margin-bottom: 1;
    }
    MessageWidget.-selected { background: #123a3e; }
    #conversation:focus MessageWidget.-selected { background: #17494d; }
    MessageWidget .reply-quote {
        height: auto; max-height: 2; color: #86aeb2;
        text-wrap: nowrap; text-overflow: ellipsis;
    }
    MessageWidget .reply-thumb, MediaGroup .reply-thumb {
        margin: 0; overflow: hidden; color: #86aeb2;
    }
    MessageWidget .message-line { height: auto; width: 1fr; }
    MessageWidget .message-media {
        height: auto; max-height: 16; width: auto; max-width: 100%;
        margin-top: 1;
    }
    MessageWidget .media-hint { height: 1; color: #86aeb2; }
    MessageWidget .media-seek { height: 1; }
    MessageWidget .reactions { height: 1; color: #86aeb2; }
    MessageWidget .album-indicator { height: 1; color: #527a80; }
    MessageWidget.-album-active { border-left: tall #5eead4; }
    MessageWidget.-tile {
        width: auto; height: auto; padding: 0; border: blank; margin: 0;
        background: transparent;
    }
    MessageWidget.-tile .message-media {
        margin-top: 0;
    }
    MessageWidget.-tile .media-cull-placeholder {
        overflow: hidden; color: #86aeb2;
    }
    MessageWidget.-tile .media-hint {
        height: 1; overflow: hidden; text-overflow: ellipsis;
    }
    MessageWidget.-tile .reactions {
        height: 1; overflow: hidden; text-overflow: ellipsis;
    }
    MessageWidget.-tile-selected {
        border: heavy #5eead4; background: #123a3e;
    }
    #new-messages {
        display: none; height: 1; margin: 0 1; padding: 0 1;
        background: #123a3e; color: #99f6e4; text-style: bold;
        border-left: tall #5eead4; text-wrap: nowrap; text-overflow: ellipsis;
    }
    #reply-bar {
        display: none; height: auto; max-height: 2; margin: 1 1 0 1;
        padding: 0 1; background: #0b2227; color: #86aeb2; overflow-y: auto;
        text-wrap: nowrap; text-overflow: ellipsis;
    }
    #reply-bar.visible { display: block; }
    #staging-strip {
        display: none; height: auto; max-height: 3; margin: 0 1;
        padding: 0; background: #071418; scrollbar-size-horizontal: 0;
    }
    #staging-strip.visible { display: block; }
    #staging-strip.compact { max-height: 1; }
    Screen.has-staged #composer { margin-top: 0; }
    Screen.has-staged.short #composer { margin: 0 1; }
    #composer {
        margin: 1; background: #0e242a; color: #e6f4f3;
        border: round #28545a;
    }
    #composer:focus { border: round #5eead4; background: #103037; }
    #composer:disabled {
        color: #86aeb2; border: round #1d4a4f; background: #0a1b20;
    }
    #status {
        height: auto; min-height: 1; max-height: 3; padding: 0 1;
        background: #0b2227; color: #a9c7ca; overflow-y: auto;
    }
    #status.busy { color: #5eead4; }
    #status.ok { color: #99f6e4; }
    #status.error {
        color: #fecdd3; background: #3b1720; text-style: bold;
    }
    #shortcuts {
        height: auto; min-height: 1; max-height: 3; padding: 0 1;
        background: #071418; color: #6f969b; overflow-y: auto;
    }
    Screen.narrow #inbox-pane {
        width: 100%; min-width: 0; max-width: 100%;
        border-right: none;
    }
    Screen.narrow #chat-pane {
        display: none; width: 100%;
    }
    Screen.narrow.chat-open #inbox-pane {
        display: none;
    }
    Screen.narrow.chat-open #chat-pane {
        display: block;
    }
    Screen.narrow #chat-title {
        padding: 1 1 0 1;
    }
    Screen.narrow #conversation {
        margin: 0;
    }
    Screen.narrow #composer {
        margin: 1 0;
    }
    Screen.narrow #staging-strip {
        margin: 0;
    }
    Screen.narrow.has-staged #composer { margin-top: 0; }
    Screen.narrow.has-staged.short #composer { margin: 0; }
    Screen.narrow.searching #inbox-pane {
        display: block;
    }
    Screen.narrow.searching #chat-pane {
        display: none;
    }
    Screen.narrow #new-messages {
        margin: 0;
    }
    Screen.tight #chat-title {
        height: 1; padding: 0 1;
    }
    Screen.tight #history-status {
        max-height: 1; padding: 0 1;
    }
    Screen.tight #conversation {
        padding: 0 1;
    }
    Screen.tight #inbox-meta {
        height: 1; padding: 0 1;
    }
    Screen.tight #status, Screen.tight #shortcuts {
        max-height: 2;
    }
    Screen.tight #composer {
        margin: 0 1;
    }
    Screen.tight.narrow #composer {
        margin: 0;
    }
    Screen.tight #new-messages {
        margin: 0 1;
    }
    Screen.tight.narrow #new-messages {
        margin: 0;
    }
    """
