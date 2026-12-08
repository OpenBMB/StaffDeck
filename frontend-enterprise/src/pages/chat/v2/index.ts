/**
 * 对话端 v2 入口。
 *
 * `ChatPage` 只从这里取页面组件；子目录（shell / messages / context）仍由
 * `ChatPageV2` 各自按需深引，避免把内部实现全部摊平成公共 API。
 */
export { default as ChatPageV2 } from './ChatPageV2';
export { default } from './ChatPageV2';