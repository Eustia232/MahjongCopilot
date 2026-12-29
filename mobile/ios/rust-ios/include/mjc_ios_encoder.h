#ifndef MJC_IOS_ENCODER_H
#define MJC_IOS_ENCODER_H

#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

/**
 * MahjongCopilot iOS 端侧观测编码器 C-ABI 头文件
 *
 * 严格对齐 v4 特征张量契约：
 * - obs:  float32[1012 * 34] = 34408 个元素（行主序，对应 [1, 1012, 34]）
 * - mask: float32[46]        （1.0 合法，0.0 非法，对应 [1, 46]）
 * - riichi_discard_mask: float32[37]（立直宣言后合法听牌切牌掩码）
 */

#define MJC_IOS_OBS_CHANNELS 1012
#define MJC_IOS_OBS_TILES 34
#define MJC_IOS_OBS_FLAT_LEN (MJC_IOS_OBS_CHANNELS * MJC_IOS_OBS_TILES)
#define MJC_IOS_ACTION_SPACE 46
#define MJC_IOS_TILE_ACTION_COUNT 37

/**
 * 创建指定座次（0~3）的编码器实例，返回不透明句柄指针（非法座次返回 NULL）。
 */
void *mjc_ios_create(uint8_t seat);

/**
 * 喂入一条 MJAI JSON 事件，返回状态码：
 * -  1: 更新成功且当前轮到自家决策（can_act == true）
 * -  0: 更新成功但当前无需自家决策（can_act == false）
 * - -1: 空指针或非法的 UTF-8 字符串
 * - -2: MJAI JSON 解析失败或状态机更新失败
 */
int32_t mjc_ios_update(void *ptr, const char *json_cstr);

/**
 * 喂入一条 MJAI JSON 事件并返回完整 UpdateSummary JSON 字符串（堆分配，须调用 mjc_ios_free_string 释放）。
 * 若输入句柄为空，仍返回 `{"ok":false,"error":...}` JSON；极少数分配失败返回 NULL。
 */
char *mjc_ios_update_json(void *ptr, const char *json_cstr);

/**
 * 释放由 mjc_ios_update_json 返回的 C 字符串。
 */
void mjc_ios_free_string(char *cstr);

/**
 * 编码当前状态的 v4 观测张量（长度 34408）与合法动作掩码（长度 46）。
 *
 * @param ptr           编码器句柄
 * @param at_kan_select 非 0 表示暗杠/加杠选牌二次推理模式，0 表示常规模式
 * @param out_obs       调用方预分配缓冲区，至少容纳 34408 个 float
 * @param out_mask      调用方预分配缓冲区，至少容纳 46 个 float
 * @return 0 表示成功；负值表示失败（-1 空指针，-2 编码内部错误）
 */
int32_t mjc_ios_encode_obs(
    void *ptr,
    int32_t at_kan_select,
    float *out_obs,
    float *out_mask
);

/**
 * 在克隆状态上推演立直宣言后的 37 维合法听牌切牌掩码（绝不污染原状态）。
 *
 * @param ptr        编码器句柄
 * @param out_mask37 调用方预分配缓冲区，至少容纳 37 个 float
 * @return 0 表示成功；负值表示失败（-1 空指针，-2 推演失败）
 */
int32_t mjc_ios_riichi_discard_mask(void *ptr, float *out_mask37);

/**
 * 销毁编码器实例并释放内存（允许传入 NULL，安全空操作）。
 */
void mjc_ios_destroy(void *ptr);

#ifdef __cplusplus
}
#endif

#endif /* MJC_IOS_ENCODER_H */
