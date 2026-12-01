/* SPDX-License-Identifier: MIT */

#include <stdint.h>

#define REG32(address) (*(volatile uint32_t *)(address))

#define RCC_CR REG32(0x40021000U)
#define RCC_CFGR REG32(0x40021004U)
#define RCC_APB2ENR REG32(0x40021018U)
#define GPIOC_CRH REG32(0x40011004U)
#define GPIOC_BSRR REG32(0x40011010U)
#define SYSTICK_CTRL REG32(0xE000E010U)
#define SYSTICK_LOAD REG32(0xE000E014U)
#define SYSTICK_VAL REG32(0xE000E018U)

#define HSI_ENABLE (1U << 0)
#define HSI_READY (1U << 1)
#define SYSCLK_SELECT_MASK (3U << 0)
#define SYSCLK_STATUS_MASK (3U << 2)
#define AHB_PRESCALER_MASK (15U << 4)
#define GPIOC_CLOCK (1U << 4)
#define LED_PIN 13U
#define LED_BIT (1U << LED_PIN)
#define LED_CONFIG_SHIFT ((LED_PIN - 8U) * 4U)
#define GPIO_OUTPUT_2MHZ_PUSH_PULL 2U
#define SYSTICK_ENABLE (1U << 0)
#define SYSTICK_CORE_CLOCK (1U << 2)
#define SYSTICK_COUNTFLAG (1U << 16)
#define HSI_HZ 8000000U
#define HALF_SECOND_TICKS (HSI_HZ / 2U)

static void select_hsi(void)
{
    RCC_CR |= HSI_ENABLE;
    while ((RCC_CR & HSI_READY) == 0U)
    {
    }
    RCC_CFGR &= ~(SYSCLK_SELECT_MASK | AHB_PRESCALER_MASK);
    while ((RCC_CFGR & SYSCLK_STATUS_MASK) != 0U)
    {
    }
}

static void init_led(void)
{
    RCC_APB2ENR |= GPIOC_CLOCK;
    (void)RCC_APB2ENR;
    /* Set the inactive level before switching the pin to output. */
    GPIOC_BSRR = LED_BIT;
    GPIOC_CRH = (GPIOC_CRH & ~(15U << LED_CONFIG_SHIFT))
                | (GPIO_OUTPUT_2MHZ_PUSH_PULL << LED_CONFIG_SHIFT);
}

static void delay_half_second(void)
{
    SYSTICK_VAL = 0U;
    SYSTICK_CTRL = SYSTICK_CORE_CLOCK | SYSTICK_ENABLE;
    while ((SYSTICK_CTRL & SYSTICK_COUNTFLAG) == 0U)
    {
    }
    SYSTICK_CTRL = 0U;
}

/* Reset_Handler calls this directly. This image needs no C runtime initialization. */
void blink_run(void)
{
    select_hsi();
    init_led();
    SYSTICK_CTRL = 0U;
    SYSTICK_LOAD = HALF_SECOND_TICKS - 1U;

    for (;;)
    {
        GPIOC_BSRR = LED_BIT << 16; /* PC13 low: assumed LED on. */
        delay_half_second();
        GPIOC_BSRR = LED_BIT;       /* PC13 high: assumed LED off. */
        delay_half_second();
    }
}
